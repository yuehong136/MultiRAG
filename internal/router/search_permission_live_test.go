package router

import (
	"context"
	"encoding/json"
	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/service"
	"multirag/internal/utility"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

type deniedSearchProbe struct{ called bool }

func (p *deniedSearchProbe) Stream(context.Context, string, *service.AskRequest, func(service.AnswerFrame) error) error {
	p.called = true
	return nil
}

func TestSearchPermissionBeforeGeneration(t *testing.T) {
	f := newChatRESTFixture(t)
	if err := f.DB.AutoMigrate(&entity.Search{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	first, second := utility.GenerateUUID(), utility.GenerateUUID()
	row := entity.Search{ID: utility.GenerateUUID(), Name: "owned", TenantID: f.owner, CreatedBy: f.owner, Status: &active, SearchConfig: entity.JSONMap{"kb_ids": []string{first, second}}}
	if err := f.DB.Create(&row).Error; err != nil {
		t.Fatal(err)
	}
	probe := &deniedSearchProbe{}
	f.router.searchHandler = handler.NewSearchHandler(service.NewSearchService(), service.NewUserService())
	f.router.searchHandler.SetCompletionDependencies(probe)
	app := gin.New()
	f.router.Setup(app)
	for _, path := range []string{"completion", "completions"} {
		for _, tc := range []struct {
			cred    string
			code    common.ErrorCode
			message string
		}{
			{f.jwt, common.CodeDataError, "You don't own the dataset " + first},
			{f.foreign, common.CodeAuthenticationError, "No authorization."},
		} {
			r := httptest.NewRequest(http.MethodPost, "/api/v1/searches/"+row.ID+"/"+path, strings.NewReader(`{"question":"Q","kb_ids":["request-id"]}`))
			r.Header.Set("Content-Type", "application/json")
			r.Header.Set("Authorization", "Bearer "+tc.cred)
			w := httptest.NewRecorder()
			app.ServeHTTP(w, r)
			var result struct {
				Code    common.ErrorCode
				Message string
			}
			if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &result) != nil || result.Code != tc.code || result.Message != tc.message || probe.called {
				t.Fatal(path, w.Code, result, probe.called)
			}
		}
	}
}

func TestOptionalKeyRequestBodies(t *testing.T) {
	f := newChatRESTFixture(t)
	f.router.systemHandler = handler.NewSystemHandler(service.NewSystemService())
	app := gin.New()
	f.router.Setup(app)
	read := func() int {
		var n int
		if err := f.Read.QueryRow("select count(*) from t_ai_api_tokens where tenant_id=$1", f.owner).Scan(&n); err != nil {
			t.Fatal(err)
		}
		return n
	}
	for _, path := range []string{"keys", "tokens"} {
		for _, tc := range []struct {
			body   string
			length int64
			code   common.ErrorCode
			delta  int
		}{
			{"", 0, 0, 1}, {"", -1, 0, 1}, {`{"name":"key"}`, -1, 0, 1}, {`{"name":`, -1, common.CodeArgumentError, 0},
		} {
			before := read()
			r := httptest.NewRequest(http.MethodPost, "/api/v1/system/"+path, strings.NewReader(tc.body))
			r.ContentLength = tc.length
			r.Header.Set("Content-Type", "application/json")
			r.Header.Set("Authorization", "Bearer "+f.jwt)
			w := httptest.NewRecorder()
			app.ServeHTTP(w, r)
			var result struct{ Code common.ErrorCode }
			if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &result) != nil || result.Code != tc.code || read() != before+tc.delta {
				t.Fatal(path, tc, w.Code, result.Code, read()-before)
			}
		}
	}
}
