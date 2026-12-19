package service

import (
	"encoding/json"
	"testing"

	"multirag/internal/entity"
)

func TestChatTopKSettings(t *testing.T) {
	for _, invalid := range []string{"null", "true", "false", "0", "-1", "1.5", "1.0", "10001", `"1"`} {
		var form struct {
			TopK ChatTopK `json:"top_k"`
		}
		if err := json.Unmarshal([]byte(`{"top_k":`+invalid+`}`), &form); err == nil {
			t.Fatalf("accepted %s", invalid)
		}
	}
	var form struct {
		TopK ChatTopK `json:"top_k"`
	}
	if err := json.Unmarshal([]byte(`{}`), &form); err != nil || form.TopK != 0 {
		t.Fatal("missing setting must be distinguishable from an invalid explicit zero")
	}
	if err := json.Unmarshal([]byte(`{"top_k":3000}`), &form); err != nil || form.TopK != 3000 {
		t.Fatal("stored value must remain readable")
	}
	if err := normalizeRESTChatFields(map[string]any{"top_k": form.TopK}); err != ErrInvalidChatTopK {
		t.Fatal("new chats cannot use legacy values")
	}
}

func TestChatTopKRetrievalRequest(t *testing.T) {
	for _, tc := range []struct {
		stored, size int64
		expected     int
	}{
		{17, 3, 17}, {83, 6, 83}, {31, 3, 31}, {73, 5, 73}, {129, 8, 129},
		{1, 6, 1}, {2048, 8, 2048}, {0, 3, 1024}, {-1, 5, 1024}, {3000, 6, 1024},
	} {
		chat := &entity.Chat{TopK: tc.stored, TopN: tc.size}
		req := completionRetrievalRequest(chat, []string{"dataset"}, "question", nil)
		if req.TopK == nil || *req.TopK != tc.expected || req.Size == nil || *req.Size != int(tc.size) || chat.TopK != tc.stored {
			t.Fatalf("unexpected request for %+v: %+v", tc, req)
		}
	}
}
