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

func TestIngestRejectsBlankIdentityBeforeBinding(t *testing.T) {
	for _, id := range []string{"", " \t "} {
		w := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(w)
		c.Request = httptest.NewRequest(http.MethodPost, "/api/v1/documents/ingest", strings.NewReader("invalid"))
		c.Set("user", &entity.User{ID: id})
		new(DocumentHandler).Ingest(c)
		var body struct {
			Code    common.ErrorCode
			Message string
			Data    any
		}
		if w.Code != http.StatusOK || json.Unmarshal(w.Body.Bytes(), &body) != nil || body.Code != common.CodeAuthenticationError || body.Message != "no authentication" || body.Data != nil {
			t.Fatalf("unexpected identity error: %d %s", w.Code, w.Body.String())
		}
	}
}
