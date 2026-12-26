package handler

import (
	"encoding/json"
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/service"
)

func TestAgentAnswerAggregation(t *testing.T) {
	respond := func(events ...service.AgentRunEvent) (int, map[string]any) {
		t.Helper()
		ch := make(chan service.AgentRunEvent, len(events))
		for _, event := range events {
			ch <- event
		}
		close(ch)
		w := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(w)
		writeAgentAnswer(c, ch, "sid")
		var response struct {
			Code int
			Data map[string]any
		}
		if err := json.Unmarshal(w.Body.Bytes(), &response); err != nil {
			t.Fatal(err, w.Body.String())
		}
		return response.Code, response.Data
	}
	message := service.AgentRunEvent{Event: "message", Data: map[string]any{"content": "hello", "reference": map[string]any{"a": "A"}}}
	end := service.AgentRunEvent{Event: "message_end", Data: map[string]any{"reference": map[string]any{"b": "B"}}}
	workflow := service.AgentRunEvent{Event: "workflow_finished", Data: map[string]any{"usage": map[string]int{"calls": 1}}}
	code, answer := respond(
		service.AgentRunEvent{Event: "node_finished", Data: map[string]any{"component_id": "llm", "outputs": map[string]any{"structured": map[string]any{"category": "yes"}}}},
		message, end, message, end, workflow)
	data := answer["data"].(map[string]any)
	if code != 0 || answer["event"] != "message_end" || data["content"] != "hellohello" || len(data["reference"].(map[string]any)) != 2 || data["usage"].(map[string]any)["calls"] != float64(1) || data["structured"].(map[string]any)["llm"].(map[string]any)["category"] != "yes" {
		t.Fatal(answer)
	}
	code, marked := respond(service.AgentRunEvent{Event: "message", Data: map[string]any{"start_to_think": true}}, message, service.AgentRunEvent{Event: "message", Data: map[string]any{"end_to_think": true}}, message, end, workflow)
	if code != 0 || marked["data"].(map[string]any)["content"] != "<think>hello</think>hello" {
		t.Fatal(code, marked)
	}
	if code, data := respond(workflow); code != 0 || len(data) != 1 || data["session_id"] != "sid" {
		t.Fatal(data)
	}
	for _, failure := range []string{"error", "cancelled"} {
		if code, data := respond(message, end, service.AgentRunEvent{Event: failure}); code == 0 || data != nil {
			t.Fatal(failure, code, data)
		}
	}
}
