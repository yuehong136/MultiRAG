package handler

import (
	"context"
	"encoding/json"
	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/service"
	"net/http/httptest"
	"strings"
	"testing"
)

type chunkRecorder struct {
	chunkService
	list   *service.ListChunksRequest
	flags  []int
	update *service.UpdateChunkRequest
}

func (r *chunkRecorder) List(_ context.Context, req *service.ListChunksRequest, actor string) (*service.ListChunksResponse, error) {
	if actor != "actor" {
		return nil, service.ErrDatasetAccessDenied
	}
	r.list = req
	return &service.ListChunksResponse{}, nil
}
func (r *chunkRecorder) SwitchChunks(_ context.Context, actor, kb, doc string, flag int, ids []string) error {
	if actor != "actor" || kb != "kb" || doc != "doc" || len(ids) != 1 || ids[0] != "c" {
		return service.ErrInvalidChunkScope
	}
	r.flags = append(r.flags, flag)
	return nil
}
func (r *chunkRecorder) UpdateChunk(_ context.Context, req *service.UpdateChunkRequest, actor string) error {
	if actor != "actor" {
		return service.ErrDatasetAccessDenied
	}
	r.update = req
	return nil
}

func TestChunkManagementRequests(t *testing.T) {
	store := &chunkRecorder{}
	h := NewChunkHandler(store, nil)
	app := gin.New()
	app.Use(func(c *gin.Context) { c.Set("user", &entity.User{ID: "actor"}) })
	route := "/:dataset_id/:document_id/chunks"
	app.GET(route, h.ListChunks)
	app.PATCH(route, h.SwitchChunks)
	app.PATCH(route+"/:chunk_id", h.UpdateChunk)
	send := func(method, suffix, body string, want int) {
		t.Helper()
		req := httptest.NewRequest(method, "/kb/doc/chunks"+suffix, strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		app.ServeHTTP(w, req)
		if w.Code != want {
			t.Fatalf("%s %s: %d %s", suffix, body, w.Code, w.Body.String())
		}
	}
	send("GET", "", "", 200)
	if r := store.list; r.AvailableInt != nil || *r.Page != 1 || *r.Size != 30 || r.DatasetID != "kb" || r.DocID != "doc" {
		t.Fatal(r)
	}
	for _, v := range []string{"false", "0"} {
		send("GET", "?keywords=cat&available="+v, "", 200)
		if r := store.list; r.AvailableInt == nil || *r.AvailableInt != 0 || r.Keywords != "cat" {
			t.Fatal(r)
		}
	}
	for _, suffix := range []string{"?available=nil", "?page_size=0", "?page=-1"} {
		send("GET", suffix, "", 400)
	}
	for _, body := range []string{`{"chunk_ids":["c"],"available":false}`, `{"chunk_ids":["c"],"available_int":0}`} {
		send("PATCH", "", body, 200)
	}
	for _, body := range []string{`{"chunk_ids":[],"available":true}`, `{"chunk_ids":["c"]}`, `{"chunk_ids":["c"],"available_int":2}`, `{"chunk_ids":["c"],"available":false,"available_int":1}`, `{"chunk_ids":["c"],"available":true,"available":false}`} {
		send("PATCH", "", body, 400)
	}
	if len(store.flags) != 2 || store.flags[0] != 0 || store.flags[1] != 0 {
		t.Fatal(store.flags)
	}
	for _, body := range []string{`{}`, `{"available":null}`, `{"dataset_id":"other","available":false}`, `{"available":false} {}`} {
		send("PATCH", "/c", body, 400)
	}
	if store.update != nil {
		t.Fatal(store.update)
	}
	send("PATCH", "/c", `{"available":false,"important_keywords":[]}`, 200)
	if r := store.update; r.DatasetID != "kb" || r.DocumentID != "doc" || r.ChunkID != "c" || r.Available == nil || *r.Available || r.ImportantKwd == nil {
		t.Fatal(r)
	}
}

func (r *chunkRecorder) StopParsing(_ context.Context, actor, kb string, req service.StopParsingRequest) (*service.StopParsingResponse, common.ErrorCode, error) {
	if actor != "actor" || kb != "kb" {
		return nil, common.CodeForbidden, service.ErrDatasetAccessDenied
	}
	if req.DocumentIDs[0] == "idle" {
		return &service.StopParsingResponse{Data: map[string]any{"error_code": "DOC_STOP_PARSING_INVALID_STATE"}}, common.CodeDataError, service.ErrDocumentStopInactive
	}
	if len(req.DocumentIDs) > 1 {
		return &service.StopParsingResponse{Data: map[string]any{"success_count": 1}, Message: "partial"}, 0, nil
	}
	return nil, 0, nil
}
func TestChunkStopParsingHTTP(t *testing.T) {
	app := gin.New()
	app.Use(func(c *gin.Context) {
		if c.GetHeader("X-Actor") != "" {
			c.Set("user", &entity.User{ID: "actor"})
		}
	})
	app.DELETE("/:dataset_id/chunks", NewChunkHandler(&chunkRecorder{}, nil).StopParsing)
	for _, test := range []struct {
		body  string
		code  common.ErrorCode
		key   string
		value any
	}{
		{"", common.CodeUnauthorized, "", nil},
		{`{}`, common.CodeDataError, "", nil},
		{`{"document_ids":[]}`, common.CodeDataError, "", nil},
		{`{"document_ids":["a"],"document_ids":["b"]}`, common.CodeDataError, "", nil},
		{`{"document_ids":["a"]}`, 0, "", nil},
		{`{"document_ids":["a","a"]}`, 0, "success_count", float64(1)},
		{`{"document_ids":["idle"]}`, common.CodeDataError, "error_code", "DOC_STOP_PARSING_INVALID_STATE"},
	} {
		req := httptest.NewRequest("DELETE", "/kb/chunks", strings.NewReader(test.body))
		if test.body != "" {
			req.Header.Set("X-Actor", "yes")
		}
		w := httptest.NewRecorder()
		app.ServeHTTP(w, req)
		var result struct {
			Code    common.ErrorCode
			Data    map[string]any
			Message string
		}
		if err := json.Unmarshal(w.Body.Bytes(), &result); err != nil || w.Code != 200 || result.Code != test.code || result.Data[test.key] != test.value || result.Message == "" {
			t.Fatal(test.body, w.Code, w.Body.String())
		}
	}
}
