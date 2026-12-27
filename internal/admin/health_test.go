package admin

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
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

type saturatedStoreError struct{}

func (saturatedStoreError) Error() string          { return "private-endpoint" }
func (saturatedStoreError) Code() common.ErrorCode { return common.CodeConnectionPoolExhausted }

func TestEngineFailureSuppressesDriverDetails(t *testing.T) {
	for _, tc := range []struct {
		err  error
		code int
	}{
		{nil, 503}, {fmt.Errorf("private-endpoint"), 503}, {fmt.Errorf("driver: %w", saturatedStoreError{}), 111},
	} {
		resp := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(resp)
		respondEngineFailure(c, tc.err)
		var result struct{ Code int }
		if err := json.Unmarshal(resp.Body.Bytes(), &result); err != nil || result.Code != tc.code || resp.Code != http.StatusServiceUnavailable || strings.Contains(resp.Body.String(), "private-endpoint") {
			t.Fatal(resp.Code, resp.Body.String(), err)
		}
	}
}
