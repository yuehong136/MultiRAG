package handler

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
)

func TestModelUsageRejectsBeforeStartingAStream(t *testing.T) {
	h := NewProviderHandler(nil, nil)
	for _, tc := range []struct {
		name, body string
		status     int
	}{
		{"invalid message", `{"stream":true}`, http.StatusBadRequest},
		{"unauthenticated", `{"message":"q","provider_name":"vllm","instance_name":"local","model_name":"model","stream":true}`, http.StatusUnauthorized},
	} {
		t.Run(tc.name, func(t *testing.T) {
			recorder := httptest.NewRecorder()
			c, _ := gin.CreateTestContext(recorder)
			c.Request = httptest.NewRequest(http.MethodPost, "/api/v1/chat/to_model", strings.NewReader(tc.body))
			c.Request.Header.Set("Content-Type", "application/json")
			h.ChatToModel(c)
			if recorder.Code != tc.status || strings.Contains(recorder.Header().Get("Content-Type"), "event-stream") {
				t.Fatalf("status=%d headers=%v", recorder.Code, recorder.Header())
			}
			if _, ok := c.Get("model_usage"); ok {
				t.Fatal("unauthenticated request started metering")
			}
		})
	}
}
