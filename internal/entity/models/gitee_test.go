package models

import (
	"fmt"
	"net/http"
	"strings"
	"testing"
)

func TestGiteeThinkingCannotReplaceBoundToolOrAnswer(t *testing.T) {
	for _, text := range []string{"", "visible"} {
		peer := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			for _, part := range []string{"<thi", "nk>private</th", "ink>" + text} {
				fmt.Fprintf(w, "data: {\"choices\":[{\"delta\":{\"content\":%q}}]}\n\n", part)
			}
			fmt.Fprint(w, "data: [DONE]\n\n")
		}))
		var answer, thought strings.Builder
		driver := NewGiteeModel(map[string]string{"default": peer.URL}, URLSuffix{Chat: "chat"})
		cfg := &ChatConfig{Tools: []map[string]any{{"type": "function", "function": map[string]any{"name": "lookup"}}}}
		err := driver.ChatStreamlyWithSender(t.Context(), "qwen3", []Message{{Role: "user", Content: "ask"}}, &APIConfig{APIKey: stringPtr("fixture")}, cfg, nil, func(content, reasoning *string) error {
			if content != nil {
				answer.WriteString(*content)
			}
			if reasoning != nil {
				thought.WriteString(*reasoning)
			}
			return nil
		})
		if thought.String() != "private" || text == "" && (err == nil || answer.Len() != 0) || text != "" && (err != nil || answer.String() != text+"[DONE]") {
			t.Fatal(text, answer.String(), thought.String(), err)
		}
	}
}
