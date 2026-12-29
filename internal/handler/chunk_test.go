package handler

import (
	docsvc "multirag/internal/service/document"

	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/service"
)

type chunkRecorder struct {
	addChunkFn func(*service.AddChunkRequest, string) (*service.AddChunkResponse, error)
	chunkService
	list      *service.ListChunksRequest
	listErr   error
	flags     []int
	update    *service.UpdateChunkRequest
	updateErr error
}

func (r *chunkRecorder) List(_ context.Context, req *service.ListChunksRequest, actor string) (*service.ListChunksResponse, error) {
	if actor != "actor" {
		return nil, service.ErrDatasetAccessDenied
	}
	r.list = req
	if r.listErr != nil {
		return nil, r.listErr
	}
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
	return r.updateErr
}

func TestChunkHandlerUpdateChunkValidationError(t *testing.T) {
	store := &chunkRecorder{updateErr: addChunkTestError{code: common.CodeArgumentError, msg: "invalid tag_feas"}}
	app := gin.New()
	app.Use(func(c *gin.Context) { c.Set("user", &entity.User{ID: "actor"}) })
	app.PATCH("/:dataset_id/:document_id/chunks/:chunk_id", NewChunkHandler(store, nil).UpdateChunk)
	req := httptest.NewRequest(http.MethodPatch, "/kb/doc/chunks/id", strings.NewReader(`{"tag_feas":{"x":0}}`))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	app.ServeHTTP(w, req)
	var result struct {
		Code    common.ErrorCode
		Message string
	}
	if w.Code != http.StatusBadRequest || json.Unmarshal(w.Body.Bytes(), &result) != nil || result.Code != common.CodeArgumentError || result.Message != "invalid tag_feas" {
		t.Fatalf("status %d, body %s", w.Code, w.Body)
	}
}

func TestChunkListIDHTTP(t *testing.T) {
	store := &chunkRecorder{}
	app := gin.New()
	app.Use(func(c *gin.Context) {
		if c.GetHeader("X-Actor") != "" {
			c.Set("user", &entity.User{ID: "actor"})
		}
	})
	app.GET("/api/v1/datasets/:dataset_id/documents/:document_id/chunks", NewChunkHandler(store, nil).ListChunks)
	for _, tc := range []struct {
		name, query, id string
		err             error
		code            common.ErrorCode
		message         string
	}{
		{"default", "", "", nil, 0, "success"},
		{"empty", "?id=&a=b", "", nil, 0, "success"},
		{"exact", "?id=last%2Bchunk&page=2&page_size=1&keywords=hidden&available=true", "last+chunk", nil, 0, "success"},
		{"missing", "?id=unknown", "unknown", service.ErrListedChunkNotFound, 102, "Chunk not found: kb/unknown"},
		{"wrong dataset", "?id=unknown", "unknown", service.ErrDatasetAccessDenied, 403, "Dataset unavailable"},
		{"wrong document", "?id=unknown", "unknown", service.ErrChunkNotFound, 404, "Chunk or document unavailable"},
		{"storage failure", "?id=unknown", "unknown", errors.New("private backend detail"), common.CodeServerError, "Chunk operation failed"},
		{"unauthenticated", "?id=hidden", "", nil, common.CodeUnauthorized, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			store.list, store.listErr = nil, tc.err
			req := httptest.NewRequest(http.MethodGet, "/api/v1/datasets/kb/documents/doc/chunks"+tc.query, nil)
			if tc.code != common.CodeUnauthorized {
				req.Header.Set("X-Actor", "actor")
			}
			w := httptest.NewRecorder()
			app.ServeHTTP(w, req)
			var body struct {
				Code    common.ErrorCode
				Message string
				Data    any
			}
			if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || body.Code != tc.code || w.Code != http.StatusOK || (tc.message != "" && body.Message != tc.message) {
				t.Fatalf("status=%d response=%s", w.Code, w.Body)
			}
			if body.Code != 0 && body.Data != nil {
				t.Fatalf("returned data on failure: %s", w.Body)
			}
			if tc.code == common.CodeUnauthorized {
				if store.list != nil {
					t.Fatal("unauthorized request reached service")
				}
			} else if store.list == nil || store.list.ChunkID != tc.id || store.list.DatasetID != "kb" || store.list.DocID != "doc" {
				t.Fatalf("unexpected list request: %#v", store.list)
			}
		})
	}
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
		return &service.StopParsingResponse{Data: map[string]any{"error_code": "DOC_STOP_PARSING_INVALID_STATE"}}, common.CodeDataError, docsvc.ErrDocumentStopInactive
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

func (r *chunkRecorder) AddChunk(_ context.Context, req *service.AddChunkRequest, userID string) (*service.AddChunkResponse, error) {
	return r.addChunkFn(req, userID)
}

type addChunkTestError struct {
	code common.ErrorCode
	msg  string
}

func (e addChunkTestError) Error() string          { return e.msg }
func (e addChunkTestError) Code() common.ErrorCode { return e.code }

func TestChunkHandlerAddChunkSuccess(t *testing.T) {
	mock := &chunkRecorder{
		addChunkFn: func(req *service.AddChunkRequest, userID string) (*service.AddChunkResponse, error) {
			if userID != "user1" {
				t.Fatalf("userID = %q, want user1", userID)
			}
			if req.DatasetID != "kb1" || req.DocumentID != "doc1" || req.Content != "chunk body" {
				t.Fatalf("unexpected request: %#v", req)
			}
			return &service.AddChunkResponse{Chunk: map[string]interface{}{"id": "chunk-1", "content": req.Content}}, nil
		},
	}

	gin.SetMode(gin.TestMode)
	r := gin.New()
	r.Use(func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "user1"})
	})
	h := &ChunkHandler{chunkService: mock}
	r.POST("/api/v1/datasets/:dataset_id/documents/:document_id/chunks", h.AddChunk)

	w := httptest.NewRecorder()
	req, _ := http.NewRequest("POST", "/api/v1/datasets/kb1/documents/doc1/chunks", strings.NewReader(`{"content":"chunk body"}`))
	req.Header.Set("Content-Type", "application/json")
	r.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	var resp map[string]interface{}
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	if resp["code"] != float64(common.CodeSuccess) {
		t.Fatalf("expected success code, got %v", resp["code"])
	}
}

func TestChunkHandlerAddChunkPathIDsOverrideBody(t *testing.T) {
	mock := &chunkRecorder{
		addChunkFn: func(req *service.AddChunkRequest, userID string) (*service.AddChunkResponse, error) {
			if req.DatasetID != "kb1" || req.DocumentID != "doc1" {
				t.Fatalf("path IDs were not preserved: %#v", req)
			}
			if req.Content != "chunk body" {
				t.Fatalf("unexpected content: %#v", req)
			}
			return &service.AddChunkResponse{Chunk: map[string]interface{}{"id": "chunk-1"}}, nil
		},
	}

	gin.SetMode(gin.TestMode)
	r := gin.New()
	r.Use(func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "user1"})
	})
	h := &ChunkHandler{chunkService: mock}
	r.POST("/api/v1/datasets/:dataset_id/documents/:document_id/chunks", h.AddChunk)

	w := httptest.NewRecorder()
	req, _ := http.NewRequest("POST", "/api/v1/datasets/kb1/documents/doc1/chunks", strings.NewReader(`{"dataset_id":"evil-kb","document_id":"evil-doc","content":"chunk body"}`))
	req.Header.Set("Content-Type", "application/json")
	r.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
}

func TestChunkHandlerAddChunkCodedError(t *testing.T) {
	mock := &chunkRecorder{
		addChunkFn: func(req *service.AddChunkRequest, userID string) (*service.AddChunkResponse, error) {
			return nil, addChunkTestError{code: common.CodeDataError, msg: "`content` is required"}
		},
	}

	gin.SetMode(gin.TestMode)
	r := gin.New()
	r.Use(func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "user1"})
	})
	h := &ChunkHandler{chunkService: mock}
	r.POST("/api/v1/datasets/:dataset_id/documents/:document_id/chunks", h.AddChunk)

	w := httptest.NewRecorder()
	req, _ := http.NewRequest("POST", "/api/v1/datasets/kb1/documents/doc1/chunks", strings.NewReader(`{"content":" "}`))
	req.Header.Set("Content-Type", "application/json")
	r.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	var resp map[string]interface{}
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	if resp["code"] != float64(common.CodeDataError) {
		t.Fatalf("expected data error code, got %v", resp["code"])
	}
}

func TestChunkHandlerAddChunkValidatesListFields(t *testing.T) {
	tests := []struct {
		name    string
		body    string
		wantMsg string
	}{
		{
			name:    "important keywords type",
			body:    `{"content":"chunk body","important_keywords":{}}`,
			wantMsg: "`important_keywords` is required to be a list",
		},
		{
			name: "keyword element type", body: `{"content":"chunk body","important_keywords":["ok",1]}`, wantMsg: "`important_keywords` must be a list of strings",
		},
		{name: "question element type", body: `{"content":"chunk body","questions":["ok",null]}`, wantMsg: "`questions` must be a list of strings"},
		{name: "question null", body: `{"content":"chunk body","questions":null}`, wantMsg: "`questions` is required to be a list"},
		{
			name:    "tag kwd element type",
			body:    `{"content":"chunk body","tag_kwd":[1]}`,
			wantMsg: "`tag_kwd` must be a list of strings",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			mock := &chunkRecorder{
				addChunkFn: func(req *service.AddChunkRequest, userID string) (*service.AddChunkResponse, error) {
					t.Fatal("service should not be called for invalid request")
					return nil, nil
				},
			}
			gin.SetMode(gin.TestMode)
			r := gin.New()
			r.Use(func(c *gin.Context) {
				c.Set("user", &entity.User{ID: "user1"})
			})
			h := &ChunkHandler{chunkService: mock}
			r.POST("/api/v1/datasets/:dataset_id/documents/:document_id/chunks", h.AddChunk)

			w := httptest.NewRecorder()
			req, _ := http.NewRequest("POST", "/api/v1/datasets/kb1/documents/doc1/chunks", strings.NewReader(tt.body))
			req.Header.Set("Content-Type", "application/json")
			r.ServeHTTP(w, req)

			var resp map[string]interface{}
			if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
				t.Fatal(err)
			}
			if w.Code != 200 || resp["code"] != float64(common.CodeDataError) || resp["message"] != tt.wantMsg {
				t.Fatalf("message = %v, want %q", resp["message"], tt.wantMsg)
			}
		})
	}
}

func TestChunkHandlerAddChunkHidesServerErrorDetails(t *testing.T) {
	mock := &chunkRecorder{
		addChunkFn: func(req *service.AddChunkRequest, userID string) (*service.AddChunkResponse, error) {
			return nil, addChunkTestError{code: common.CodeServerError, msg: "encode chunk embedding: provider secret"}
		},
	}

	gin.SetMode(gin.TestMode)
	r := gin.New()
	r.Use(func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "user1"})
	})
	h := &ChunkHandler{chunkService: mock}
	r.POST("/api/v1/datasets/:dataset_id/documents/:document_id/chunks", h.AddChunk)

	w := httptest.NewRecorder()
	req, _ := http.NewRequest("POST", "/api/v1/datasets/kb1/documents/doc1/chunks", strings.NewReader(`{"content":"chunk body"}`))
	req.Header.Set("Content-Type", "application/json")
	r.ServeHTTP(w, req)

	var resp map[string]interface{}
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	if resp["message"] != "Failed to add chunk" {
		t.Fatalf("message = %v, want generic failure", resp["message"])
	}
	if strings.Contains(w.Body.String(), "provider secret") {
		t.Fatalf("server error details leaked: %s", w.Body.String())
	}
}

type parseDocumentRecorder struct {
	chunkService
	request *service.ParseFileRequest
}

func (r *parseDocumentRecorder) Parse(_ context.Context, actor, dataset string, req *service.ParseFileRequest) (map[string]any, common.ErrorCode, error) {
	if actor != "actor" || dataset != "kb" {
		return nil, common.CodeDataError, service.ErrDatasetAccessDenied
	}
	r.request = req
	if len(req.DocumentIDs) > 1 {
		return map[string]any{"success_count": 1, "errors": []string{"duplicate"}}, common.CodeSuccess, nil
	}
	return nil, common.CodeSuccess, nil
}

func TestParseDocumentsSelectionHTTP(t *testing.T) {
	recorder := &parseDocumentRecorder{}
	app := gin.New()
	app.Use(func(c *gin.Context) { c.Set("user", &entity.User{ID: "actor"}) })
	app.POST("/:dataset_id/documents/parse", NewChunkHandler(recorder, nil).ParseDocuments)
	for _, tc := range []struct {
		body  string
		count int
	}{
		{`{}`, 0},
		{`{"documents":["a"],"dataset_id":"kb"}`, 0},
		{`{"document_ids":[]}`, 0},
		{`{"document_ids":null}`, 0},
		{`{"document_ids":[3]}`, 0},
		{`{"document_ids":["a"],"document_ids":["b"]}`, 0},
		{`{"document_ids":["a"]} {}`, 0},
		{`{"document_ids":["a"]}`, 1},
		{`{"document_ids":["a","a"]}`, 1},
	} {
		recorder.request = nil
		w := httptest.NewRecorder()
		app.ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/kb/documents/parse", strings.NewReader(tc.body)))
		var response struct {
			Code common.ErrorCode
			Data struct {
				Count int `json:"success_count"`
			}
		}
		want := common.CodeDataError
		if tc.count > 0 {
			want = common.CodeSuccess
		}
		if w.Code != http.StatusOK || json.Unmarshal(w.Body.Bytes(), &response) != nil || response.Code != want || response.Data.Count != tc.count || (recorder.request != nil) != (tc.count > 0) {
			t.Errorf("%s: status %d response %s service called %t", tc.body, w.Code, w.Body.String(), recorder.request != nil)
		}
	}
}
