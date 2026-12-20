package admin

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
)

func TestAdminResponseStatusAndAbort(t *testing.T) {
	h := &Handler{}
	r := gin.New()
	r.GET("/private", h.AuthMiddleware(), func(*gin.Context) { t.Fatal("reached protected handler without a token") })
	r.POST("/login", h.Login)
	r.GET("/license", h.ShowLicense)
	r.NoRoute(h.HandleNoRoute)
	for _, tc := range []struct {
		method, path string
		status       int
		code         common.ErrorCode
	}{
		{http.MethodGet, "/private", http.StatusUnauthorized, common.CodeUnauthorized},
		{http.MethodPost, "/login", http.StatusBadRequest, common.CodeBadRequest},
		{http.MethodGet, "/unknown", http.StatusNotFound, common.CodeNotFound},
		{http.MethodGet, "/license", http.StatusNotImplemented, common.CodeServerError},
	} {
		t.Run(tc.path, func(t *testing.T) {
			rec := httptest.NewRecorder()
			r.ServeHTTP(rec, httptest.NewRequest(tc.method, tc.path, nil))
			var body ErrorResponse
			if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
				t.Fatal(err)
			}
			if rec.Code != tc.status || body.Code != int(tc.code) || body.Message == "" {
				t.Fatalf("got HTTP %d and %s", rec.Code, rec.Body)
			}
		})
	}
}
