package service

import (
	"multirag/internal/entity/models"
	"multirag/internal/tokenizer"
	"strings"
	"testing"
)

func TestFitChatHistoryPreservesMediaAndInput(t *testing.T) {
	window := 100
	original := strings.Repeat(" abc", 120)
	parts := []any{map[string]any{"type": "text", "text": original}, map[string]any{"type": "image_url", "image_url": map[string]any{"url": "https://example.invalid/1.png"}}}
	history := []models.Message{{Role: "system", Content: "rules"}, {Role: "assistant", Content: "old"}, {Role: "user", Content: parts}}
	settings := map[string]any{"max_tokens": float64(1000)}
	got, err := fitChatHistory(history, &models.ChatModel{ModelConfig: models.ChatConfig{ContextLength: window}}, settings)
	if err != nil || len(got) != 2 || got[0].Role != "system" {
		t.Fatal(got, err)
	}
	kept, err := models.ContentParts(got[1].Content)
	if err != nil || len(kept) != 2 || kept[1]["type"] != "image_url" || kept[0]["text"] == original || parts[0].(map[string]any)["text"] != original {
		t.Fatal(kept, err)
	}
	if settings["max_tokens"].(int) < 3 || settings["max_tokens"].(int) >= window {
		t.Fatal(settings)
	}
	window = 0
	got, err = fitChatHistory([]models.Message{{Role: "user", Content: strings.Repeat(" abc", 10000)}}, &models.ChatModel{ModelConfig: models.ChatConfig{ContextLength: window}}, nil)
	if err != nil || len(got) != 1 || tokenizer.NumTokensFromString(got[0].Content.(string)) > 7946 {
		t.Fatal(err)
	}
}

func TestFitChatHistoryClipsOutputIndependently(t *testing.T) {
	history := []models.Message{{Role: "system", Content: "instructions"}, {Role: "assistant", Content: strings.Repeat(" text", 512)}, {Role: "user", Content: "hello"}}
	chat := &models.ChatModel{ModelConfig: models.ChatConfig{ContextLength: 200000, MaxOutput: 64}}
	for _, request := range []int{-1, 0, 22, 100000} {
		settings := map[string]any{}
		expected := 64
		if request >= 0 {
			settings["max_tokens"] = request
			expected = min(request, 64)
		}
		fitted, err := fitChatHistory(history, chat, settings)
		if err != nil || len(fitted) != len(history) || fitted[1].Content != history[1].Content || settings["max_tokens"] != expected {
			t.Fatal(err, settings)
		}
	}
	settings := map[string]any{}
	chat.ModelConfig.MaxOutput = 0
	if _, err := fitChatHistory(history, chat, settings); err != nil || len(settings) != 0 {
		t.Fatal("window leaked as output", settings, err)
	}
	chat.ModelConfig.ContextLength = 1
	if _, err := fitChatHistory(history, chat, settings); err == nil {
		t.Fatal("accepted impossible window")
	}
}
