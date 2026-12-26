package handler

import (
	"context"
	"encoding/json"
	"github.com/gin-gonic/gin"
	"multirag/internal/service"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestAgentStreamSessionAndCallbacks(t *testing.T) {
	render := func(session string, cancelled bool, items ...service.AgentRunEvent) string {
		w := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(w)
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		if cancelled {
			cancel()
		}
		c.Request = httptest.NewRequestWithContext(ctx, "POST", "/", nil)
		events := make(chan service.AgentRunEvent, len(items))
		for _, item := range items {
			events <- item
		}
		close(events)
		writeAgentEventStream(c, events, session)
		return w.Body.String()
	}
	if raw := render("session", false); !strings.Contains(raw, `"session_id":"session"`) || strings.Count(raw, "[DONE]") != 1 || !strings.HasSuffix(raw, "\n\ndata:[DONE]\n\n") {
		t.Fatal(raw)
	}
	if raw := render("session", true); raw != "" {
		t.Fatal(raw)
	}
	if raw := render("", false); raw != "data:[DONE]\n\n" {
		t.Fatal(raw)
	}
	if frame := render("", false, service.AgentRunEvent{Event: "workflow_finished"}); !strings.HasSuffix(frame, "\n\ndata:[DONE]\n\n") || strings.Count(frame, "[DONE]") != 1 {
		t.Fatal(frame)
	}
	for _, surface := range []string{"", "session"} {
		for _, terminal := range []string{"error", "cancelled"} {
			raw := render(surface, false, service.AgentRunEvent{Event: "message", Data: map[string]any{"content": "partial"}}, service.AgentRunEvent{Event: terminal}, service.AgentRunEvent{Event: "done"})
			if surface != "" && (!strings.Contains(raw, `"event":"error"`) || strings.Contains(raw, `"message":"Task has been canceled"`) != (terminal == "cancelled")) {
				t.Fatalf("wrong completion error: %s", raw)
			}
			if strings.Contains(raw, "[DONE]") || !strings.Contains(raw, "partial") {
				t.Fatal(raw)
			}
		}
		done := render(surface, false, service.AgentRunEvent{Event: "done"}, service.AgentRunEvent{Event: "done"})
		if done != "data:[DONE]\n\n" {
			t.Fatalf("wrong terminal for %s: %q", surface, done)
		}
	}
	raw := render("session", false, service.AgentRunEvent{SessionID: "session", Event: "waiting_for_user", Data: map[string]any{"fn": func() {}, "question": "q"}})
	if strings.Count(raw, "session_id") != 1 || !strings.Contains(raw, `"fn":null`) || !strings.Contains(raw, `"question":"q"`) || strings.Count(raw, "[DONE]") != 1 || !strings.HasSuffix(raw, "\n\ndata:[DONE]\n\n") {
		t.Fatal(raw)
	}

	raw = render("session", false, service.AgentRunEvent{Event: "message", SessionID: "session", MessageID: "msg-1", TaskID: "task-1", CreatedAt: 123, Data: map[string]any{"content": "hi back"}}, service.AgentRunEvent{Event: "done"})
	for _, part := range []string{`"event":"message"`, `"session_id":"session"`, `"message_id":"msg-1"`, `"task_id":"task-1"`, `"data":{"content":"hi back"}`, `"created_at":123`} {
		if !strings.Contains(raw, part) {
			t.Fatalf("missing %q in %s", part, raw)
		}
	}
	if strings.Count(raw, "[DONE]") != 1 || strings.Contains(raw, `"answer":`) {
		t.Fatal(raw)
	}
	raw = render("session", false, service.AgentRunEvent{Event: "error", Data: map[string]any{"message": "private-err"}})
	if strings.Contains(raw, "private-err") || strings.Contains(raw, "[DONE]") || !strings.Contains(raw, `"code":500`) || !strings.Contains(raw, `"data":false`) {
		t.Fatal(raw)
	}

	raw = render("session", false, service.AgentRunEvent{Event: "waiting_for_user", Data: map[string]any{"interrupt_id": "i", "input_spec": map[string]any{"tips": "confirm", "inputs": map[string]any{"approve": true}}}})
	var form service.AgentRunEvent
	line, _, _ := strings.Cut(raw, "\n")
	if err := json.Unmarshal([]byte(strings.TrimPrefix(line, "data: ")), &form); err != nil || form.Data["tips"] != "confirm" || form.Data["inputs"] == nil || form.Data["interrupt_id"] != "i" || form.Data["input_spec"] == nil {
		t.Fatalf("form or resume state lost: %s", raw)
	}
}
