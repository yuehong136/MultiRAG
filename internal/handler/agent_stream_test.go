package handler

import (
	"context"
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
	if raw := render("session", false); !strings.Contains(raw, `"session_id":"session"`) || strings.Count(raw, "[DONE]") != 1 || !strings.HasSuffix(raw, "\n\ndata: [DONE]\n\n") {
		t.Fatal(raw)
	}
	if raw := render("session", true); raw != "" {
		t.Fatal(raw)
	}
	if raw := render("", false); raw != "" {
		t.Fatal(raw)
	}
	if frame := render("", false, service.AgentRunEvent{Event: "workflow_finished"}); !strings.HasSuffix(frame, "\n\n") || strings.Contains(frame, "[DONE]") {
		t.Fatal(frame)
	}
	raw := render("session", false, service.AgentRunEvent{SessionID: "session", Event: "waiting_for_user", Data: map[string]any{"fn": func() {}, "question": "q"}})
	if strings.Count(raw, "session_id") != 1 || !strings.Contains(raw, `"fn":null`) || !strings.Contains(raw, `"question":"q"`) || strings.Count(raw, "[DONE]") != 1 || !strings.HasSuffix(raw, "\n\ndata: [DONE]\n\n") {
		t.Fatal(raw)
	}
}
