package handler

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/entity"
	"multirag/internal/service"
)

func TestBulkDeleteChatsHandlerRejectsAmbiguousSelections(t *testing.T) {
	h := NewChatHandler(service.NewChatService(), nil)
	for _, body := range []string{`{"dialog_ids":["a"]}`, `{"delete_all":1}`, `{"delete_all":"true"}`, `{"delete_all":true,"ids":[]}`, `{"delete_all":true,"ids":null}`, `{"chat_id":"a","ids":[]}`, `{"delete_all":false,"delete_all":true}`, `{"delete_all":true}{}`, `{"DELETE_ALL":true}`} {
		w := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(w)
		c.Request = httptest.NewRequest(http.MethodDelete, "/api/v1/chats", strings.NewReader(body))
		c.Set("user", &entity.User{ID: "owner"})
		h.BulkDeleteChats(c)
		var response struct{ Code int }
		if err := json.Unmarshal(w.Body.Bytes(), &response); err != nil || w.Code != 400 || response.Code != 400 {
			t.Fatalf("body %q: %d %s", body, w.Code, w.Body.String())
		}
	}
}
