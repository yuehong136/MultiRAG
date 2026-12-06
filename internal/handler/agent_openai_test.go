package handler

import (
	"encoding/json"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/service"
)

func TestAgentOpenAIExceptionalTerminals(t *testing.T) {
	for _, tc := range []struct {
		name   string
		event  service.AgentRunEvent
		code   common.ErrorCode
		detail string
	}{
		{"cancel", service.AgentRunEvent{Event: "cancelled"}, common.CodeConflict, "cancelled"},
		{"error", service.AgentRunEvent{Event: "error", Data: map[string]any{"kind": "internal", "message": "private fixture"}}, common.CodeServerError, "Agent execution failed."},
		{"wait", service.AgentRunEvent{Event: "waiting_for_user", Data: map[string]any{"input_spec": map[string]any{"component_id": "wait", "tips": "confirm"}}}, common.CodeConflict, "confirm"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			events := func() <-chan service.AgentRunEvent {
				ch := make(chan service.AgentRunEvent, 2)
				ch <- service.AgentRunEvent{Event: "message", Data: map[string]any{"content": "prefix"}}
				ch <- tc.event
				close(ch)
				return ch
			}
			_, code, message := collectOpenAICompatCompletion(events(), "sid", "aid", 2)
			if code != tc.code || !strings.Contains(message, tc.detail) || strings.Contains(message, "private fixture") {
				t.Fatal(code, message)
			}
			w := httptest.NewRecorder()
			c, _ := gin.CreateTestContext(w)
			c.Request = httptest.NewRequest("POST", "/", nil)
			(&AgentHandler{}).streamOpenAICompat(c, events(), "sid", "aid", 2)
			wire := w.Body.String()
			if strings.Contains(wire, "[DONE]") || strings.Contains(wire, "private fixture") || !strings.Contains(wire, `"finish_reason":"`+tc.event.Event+`"`) || !strings.Contains(wire, tc.detail) {
				t.Fatal(wire)
			}
		})
	}
}

func TestAgentFilesWireShapes(t *testing.T) {
	for _, tc := range []struct {
		data string
		n    int
		good bool
	}{
		{`null`, 0, true}, {`[]`, 0, true}, {`[{"id":"first"}]`, 1, true}, {`[[{"id":"first"}],[{"id":"ignored"}]]`, 1, true}, {`[[],[{"id":"ignored"}]]`, 0, true}, {`{"id":"bad"}`, 0, false}, {`[{"id":"bad"},[]]`, 0, false},
	} {
		var files agentFiles
		err := json.Unmarshal([]byte(tc.data), &files)
		if (err == nil) != tc.good || len(files) != tc.n || len(files) > 0 && files[0]["id"] != "first" {
			t.Fatalf("%s: %v %v", tc.data, files, err)
		}
	}
}
