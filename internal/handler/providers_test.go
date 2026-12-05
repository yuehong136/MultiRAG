package handler

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/entity"
)

func TestProviderHandlerEnableOrDisableModelRejectsInvalidRequest(t *testing.T) {
	app := gin.New()
	app.Use(func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "owner"})
	})
	app.PATCH("/providers/:provider_name/instances/:instance_name/models/*model_name", NewProviderHandler(nil, nil).EnableOrDisableModel)
	for _, test := range []struct{ name, suffix, body string }{
		{"missing selector", "/", `{"status":"active"}`},
		{"invalid status", "/some/model", `{"status":"disabled"}`},
		{"malformed model ID", "/", `{"model_id":17,"status":"active"}`},
	} {
		t.Run(test.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodPatch, "/providers/OpenAI/instances/default/models"+test.suffix, strings.NewReader(test.body))
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			app.ServeHTTP(w, req)
			var result struct{ Code common.ErrorCode }
			if err := json.Unmarshal(w.Body.Bytes(), &result); err != nil || w.Code != http.StatusBadRequest || result.Code != common.CodeBadRequest {
				t.Fatalf("invalid request returned %d, %s", w.Code, w.Body.String())
			}
		})
	}
}
