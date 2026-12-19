package types

import "testing"

func TestMemoryMessageScopeRejectsAmbiguousAndForeignKeys(t *testing.T) {
	for _, req := range []SearchRequest{
		{IndexNames: []string{"memory_owner"}},
		{IndexNames: []string{"memory_owner", "memory_foreign"}, Filter: map[string]any{"memory_id": []string{"bank"}}},
		{IndexNames: []string{"memory_owner"}, Filter: map[string]any{"memory_id": []string{"bank", "other"}}},
		{IndexNames: []string{"memory_owner"}, Filter: map[string]any{"memory_id": []string{"bank"}}, KbIDs: []string{"kb"}},
		{IndexNames: []string{"memory_*"}, Filter: map[string]any{"memory_id": []string{"bank"}}},
	} {
		if _, err := req.MemoryScope(); err == nil {
			t.Error("ambiguous or mixed search scope accepted", req)
		}
	}
	index, id, err := MemoryMessageAddress("owner", "bank_a", 0)
	if err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{"bank_b_0", "bank_a_00", "bank_a_-1", "bank_a_+1", "bank_a_9223372036854775808"} {
		if _, err := MemoryMessageID(index, key, []string{"bank_a"}); err == nil {
			t.Error("bad physical key", key)
		}
	}
	for _, updates := range []map[string]any{{"status": 1, "content": "x"}, {"status": -1}, {"status": true}, {"status": float64(1)}, {"status": nil}} {
		if _, _, _, err := MemoryStatusUpdate(index, "bank_a", map[string]any{"id": id}, updates); err == nil {
			t.Error("ignored invalid update", updates)
		}
	}
	if _, _, _, err := MemoryStatusUpdate(index, "bank_a", map[string]any{"id": id, "memory_id": "bank_b"}, map[string]any{"status": 1}); err == nil {
		t.Error("ignored conflicting mutation scope")
	}
}
