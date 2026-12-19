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
	got, err := fitChatHistory(history, &models.ChatModel{ModelConfig: models.ChatConfig{MaxTokens: &window}}, settings)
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
	got, err = fitChatHistory([]models.Message{{Role: "user", Content: strings.Repeat(" abc", 10000)}}, &models.ChatModel{ModelConfig: models.ChatConfig{MaxTokens: &window}}, nil)
	if err != nil || len(got) != 1 || tokenizer.NumTokensFromString(got[0].Content.(string)) > 7946 {
		t.Fatal(err)
	}
}
