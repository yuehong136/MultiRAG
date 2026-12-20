package admin

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/service"
)

func TestAdminHealthzRoutes(t *testing.T) {
	router := gin.New()
	NewRouter(&Handler{}).Setup(router)
	for path, status := range map[string]int{"/": 200, "/live": 200, "/health": 404, "/healthz": 500} {
		resp := httptest.NewRecorder()
		router.ServeHTTP(resp, httptest.NewRequest(http.MethodGet, path, nil))
		var result struct {
			Code *common.ErrorCode       `json:"code"`
			Data service.HealthzResponse `json:"data"`
		}
		if err := json.Unmarshal(resp.Body.Bytes(), &result); err != nil || resp.Code != status || result.Code == nil || (*result.Code == 0) != (status == 200) {
			t.Fatal(path, resp.Code, resp.Body.String(), err)
		}
		if path == "/healthz" && (result.Data.Status != "nok" || result.Data.MessageQueue != "nok" || result.Data.Meta["message_queue"].Reason != "uninitialized") {
			t.Fatal(result.Data)
		}
	}
}
