package common

import (
	"encoding/json"
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"
)

func TestSuccessListTotal(t *testing.T) {
	for _, total := range []int64{0, 17} {
		response := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(response)
		SuccessList(c, []int(nil), total, "ok")
		var body struct {
			Total *int64 `json:"total"`
			Data  []int  `json:"data"`
		}
		if err := json.Unmarshal(response.Body.Bytes(), &body); err != nil || body.Total == nil || *body.Total != total || body.Data == nil || len(body.Data) != 0 {
			t.Fatal(response.Body.String(), err)
		}
	}
	response := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(response)
	SuccessWithData(c, []int{}, "ok")
	var body map[string]any
	if err := json.Unmarshal(response.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	if _, ok := body["total"]; ok {
		t.Fatal("non-paginated response included total")
	}
}
