package elasticsearch

import (
	"encoding/json"
	"testing"
)

func TestMapMemoryMessageToESDoc(t *testing.T) {
	raw := map[string]any{"memory_id": "m", "message_id": int64(9007199254740993), "message_type": "semantic", "source_id": int64(42), "agent_id": "a", "session_id": "s", "user_id": "u", "content": "知识库条目 mixed text", "status": true, "forget_at": nil, "valid_at": "2026-01-01 00:00:00", "q_2_vec": []float64{0, 1}, "content_ltks": "forged", "_memory_embd_id": "secret", "kb_id": "kb"}
	doc := mapMemoryMessageToESDoc(raw)
	if doc["message_type_kwd"] != "semantic" || doc["status_int"] != 1 || doc["content_ltks"] != raw["content"] || doc["tokenized_content_ltks"] == "" || doc["tokenized_content_ltks"] != tokenizeMemoryMessageContent(raw["content"].(string)) {
		t.Fatalf("invalid memory storage fields: %#v", doc)
	}
	for _, k := range []string{"content", "message_type", "status", "_memory_embd_id", "kb_id"} {
		if _, ok := doc[k]; ok {
			t.Fatalf("unexpected field %s", k)
		}
	}
	for _, k := range []string{"message_id", "source_id", "memory_id", "agent_id", "session_id", "user_id", "valid_at", "forget_at"} {
		if val, ok := doc[k]; !ok || val != raw[k] {
			t.Fatalf("missing %s", k)
		}
	}
	if len(doc["q_2_vec"].([]float64)) != 2 || raw["content_ltks"] != "forged" {
		t.Fatal("input mutated or vector lost")
	}
}

func TestMapMemoryMessageESUpdateFieldsRefreshesTokens(t *testing.T) {
	for _, inactive := range []any{0, false, "false", int64(0), json.Number("0")} {
		doc := mapMemoryMessageESUpdateFields(map[string]any{"content": "fresh content", "status": inactive})
		if doc["status_int"] != 0 || doc["content_ltks"] != "fresh content" || doc["tokenized_content_ltks"] != tokenizeMemoryMessageContent("fresh content") {
			t.Fatal(doc)
		}
	}
	status := mapMemoryMessageESUpdateFields(map[string]any{"status": true})
	if len(status) != 1 || status["status_int"] != 1 {
		t.Fatal(status)
	}
}

func TestMemoryRejectsUnboundExtractionBeforeInsert(t *testing.T) {
	engine := &elasticsearchEngine{}
	for _, tc := range []struct {
		kind   string
		source int64
	}{{"raw", 1}, {"unregistered", 3}, {"episodic", 0}, {"procedural", 5}, {"semantic", -3}} {
		row := map[string]any{"id": "m_5", "memory_id": "m", "message_id": int64(5), "source_id": tc.source, "message_type": tc.kind, "content": "snippet", "q_2_vec": []float64{1, 0}}
		if _, err := engine.InsertMemoryMessage(t.Context(), "memory_t", "m", row); err == nil {
			t.Fatalf("unexpected success %v", tc)
		}
	}
}
