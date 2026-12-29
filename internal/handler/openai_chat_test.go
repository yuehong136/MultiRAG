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

func TestOpenAIRejectsInvalidRequestsBeforeCallingModel(t *testing.T) {
	for _, test := range []struct {
		body string
		code common.ErrorCode
	}{
		{`{"model":"model"}`, common.CodeDataError},
		{`{"messages":[{"role":"assistant","content":"hi"}]}`, common.CodeDataError},
		{`{"messages":[{"role":"user","content":"hi"}],"extra_body":[]}`, common.CodeArgumentError},
		{`{"messages":[{"role":"user","content":"hi"}],"extra_body":{"metadata_condition":4}}`, common.CodeArgumentError},
		{`{"messages":[{"role":"user","content":"hi"}],"extra_body":{"reference_metadata":{"fields":[null]}}}`, common.CodeArgumentError},
		{`{"messages":[{"role":"user","content":"hi"}],"extra_body":{"reference_metadata":{"fields":["name",4]}}}`, common.CodeArgumentError},
		{`{"messages":[{"role":"user","content":"hi"}],"extra_body":{"reference_metadata":{"fields":"name"}}}`, common.CodeArgumentError},
		{`{"messages":[{"role":"user","content":"hi"}]}{}`, common.CodeArgumentError},
		{`{`, common.CodeArgumentError},
	} {
		w := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(w)
		c.Params = gin.Params{{Key: "chat_id", Value: "chat"}}
		c.Set("user", &entity.User{ID: "test"})
		c.Request = httptest.NewRequest(http.MethodPost, "/", strings.NewReader(test.body))
		NewOpenAIChatHandler(nil).OpenAIChatCompletions(c)
		var resp struct {
			Code    common.ErrorCode
			Message string
		}
		if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil || resp.Code != test.code || resp.Message == "" {
			t.Fatal(test.body, w.Body.String(), err)
		}
	}
}
