package main

import (
	"github.com/gin-gonic/gin"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestRESTSeparatorsPreserveResource(t *testing.T) {
	for _, root := range []string{"/api/v1", "/admin"} {
		e := gin.New()
		var touched int
		e.DELETE(root+"/chats/:chat_id", func(c *gin.Context) { touched++; c.Status(200) })
		e.DELETE(root+"/chats/:chat_id/sessions", func(c *gin.Context) {
			if c.GetHeader("Authorization") == "" {
				c.Status(401)
				return
			}
			if c.Param("chat_id") != "one" || c.Query("x") != "a//b" {
				t.Error("wrong resource")
			}
			touched++
			c.Status(204)
		})
		handler := restHandler(e)
		for _, tc := range []struct {
			path   string
			auth   bool
			status int
		}{
			{"/chats/one/sessions", true, 204}, {"//chats//one/sessions", true, 204},
			{"//chats/one//sessions", false, 401}, {"/chats//sessions", true, 404}, {"//chats///sessions", true, 404},
			{"//chats/../sessions", true, 404}, {"//chats/%2F/sessions", true, 404},
		} {
			req := httptest.NewRequest(http.MethodDelete, root+tc.path+"?x=a//b", nil)
			if tc.auth {
				req.Header.Set("Authorization", "fixture")
			}
			w := httptest.NewRecorder()
			handler.ServeHTTP(w, req)
			if w.Code != tc.status || req.URL.Path != root+tc.path && tc.status != 404 {
				t.Fatal(tc, w.Code)
			}
		}
		if touched != 2 {
			t.Fatal(touched)
		}
	}
}
