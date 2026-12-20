package common

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"testing"

	"github.com/gin-gonic/gin"
)

func TestResponseEnvelopes(t *testing.T) {
	for _, tc := range []struct {
		name     string
		write    func(*gin.Context)
		status   int
		expected string
	}{
		{"with data", func(c *gin.Context) { SuccessWithData(c, false, "ok") }, 200, `{"code":0,"message":"ok","data":false}`},
		{"no message", func(c *gin.Context) { SuccessNoMessage(c, []string{}) }, 200, `{"code":0,"message":null,"data":[]}`},
		{"no data", func(c *gin.Context) { SuccessNoData(c, []string{"ready"}) }, 200, `{"code":0,"message":["ready"],"data":null}`},
		{"message", func(c *gin.Context) { SuccessWithMessage(c, "updated") }, 200, `{"code":0,"message":"updated","data":null}`},
		{"business error without data key", func(c *gin.Context) { ErrorWithCode(c, int(CodeDataError), "invalid") }, 200, `{"code":102,"message":"invalid"}`},
		{"partial result", func(c *gin.Context) { ResponseWithCodeData(c, CodeServerError, []string{"saved"}, "failed") }, 200, `{"code":500,"data":["saved"],"message":"failed"}`},
		{"independent HTTP and business codes", func(c *gin.Context) {
			ResponseWithHttpCodeData(c, http.StatusBadRequest, CodeArgumentError, nil, "invalid")
		}, 400, `{"code":101,"message":"invalid","data":null}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := httptest.NewRecorder()
			c, _ := gin.CreateTestContext(w)
			tc.write(c)
			var got, want map[string]any
			if err := json.Unmarshal([]byte(tc.expected), &want); err != nil {
				t.Fatal(err)
			}
			if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
				t.Fatal(err)
			}
			if w.Code != tc.status || !reflect.DeepEqual(got, want) || w.Header().Get("Content-Type") != "application/json; charset=utf-8" {
				t.Fatalf("unexpected response %d %v %s", w.Code, w.Header(), w.Body.String())
			}
		})
	}
}
