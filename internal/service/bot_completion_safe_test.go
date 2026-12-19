package service

import (
	"net/http/httptest"
	"strings"
	"testing"
)

func TestChatbotFrameSafeReferences(t *testing.T) {
	w := httptest.NewRecorder()
	if err := WriteChatbotFrame(w, ChatbotSSEFrame{Data: "answer", Reference: map[string]any{"hook": func() {}, "n": 1}}); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(w.Body.String(), `"reference":{"hook":null,"n":1}`) {
		t.Fatal(w.Body.String())
	}
}
