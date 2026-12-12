package handler

import (
	"encoding/json"
	"github.com/gin-gonic/gin"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestSearchbotDetailRequiresOneObjectAndOneBearer(t *testing.T) {
	for _, tc := range []struct {
		query   string
		headers []string
	}{
		{"", nil}, {"search_id=%20", nil}, {"search_id=a&search_id=b", []string{"Bearer b"}},
		{"search_id=a", nil}, {"search_id=a", []string{"Bearer b", "Bearer c"}},
		{"search_id=a", []string{"Basic b"}}, {"search_id=a", []string{"Bearer b,c"}},
	} {
		w := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(w)
		c.Request = httptest.NewRequest(http.MethodGet, "/api/v1/searchbots/detail?"+tc.query, nil)
		for _, h := range tc.headers {
			c.Request.Header.Add("Authorization", h)
		}
		NewSearchbotHandler(nil).SearchbotDetail(c)
		var out struct {
			Code int
			Data any
		}
		if json.Unmarshal(w.Body.Bytes(), &out) != nil || out.Code == 0 || out.Data != nil || w.Header().Get("Cache-Control") != "no-store" {
			t.Fatal(w.Body.String())
		}
	}
}
