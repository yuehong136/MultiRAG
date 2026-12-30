package service

import (
	"context"
	"errors"
	"reflect"
	"strings"
	"testing"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

func TestMemoryExtractionPayloads(t *testing.T) {
	kinds := getTypesToExtract([]string{"RAW", "semantic", "semantic", "unknown", "EPISODIC", "procedural"})
	if !reflect.DeepEqual(kinds, []string{"semantic", "episodic", "procedural"}) {
		t.Fatal(kinds)
	}
	system := PromptAssembler{}.AssembleSystemPrompt(kinds[:2])
	if strings.Index(system, "SEMANTIC") < 0 || strings.Index(system, "SEMANTIC") > strings.Index(system, "EPISODIC") || strings.Contains(system, "PROCEDURAL") {
		t.Fatal("type selection")
	}
	const reference = "2024-03-02 00:12:34"
	response := "```json\n" + `{"raw":[{"content":"unsafe"}],"unknown":5,"procedural":[{"content":"ignore"}],"semantic":[{"content":"  "},{"content":" fact ","valid_at":"bad","invalid_at":"2026-01-02T19:00:00-05:00","message_type":"raw","id":777}],"episodic":[{"content":"visit","valid_at":"2024-06-07"}]}` + "\n```"
	rows, err := parseMemoryExtraction(response, kinds[:2], reference)
	if err != nil || len(rows) != 2 || rows[0].ID != 0 || rows[0].Type != "semantic" || rows[0].Content != "fact" || rows[0].ValidAt != reference || rows[0].InvalidAt != "2026-01-02 19:00:00" || rows[1].ValidAt != "2024-06-07 00:00:00" {
		t.Fatal(rows, err)
	}
	for _, bad := range []string{"", "malformed", "**ERROR**: {}", "[]", `{"semantic":"malformed"}`} {
		if _, err := parseMemoryExtraction(bad, kinds, reference); !errors.Is(err, errMemoryReply) {
			t.Fatal("bad answer", bad, err)
		}
	}
	rows, err = parseMemoryExtraction(`{"semantic":[]}`, kinds, reference)
	if err != nil || len(rows) > 0 {
		t.Fatal("empty result")
	}
	rows, err = extractMemory(t.Context(), &entity.Memory{MemoryType: int64(dao.MemoryTypeRaw)}, nil)
	if err != nil || len(rows) > 0 {
		t.Fatal("raw-only extraction reached a model")
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if ack, err := (*MemoryMessageService)(nil).HandleSaveToMemoryTask(ctx, "task"); ack || !errors.Is(err, context.Canceled) {
		t.Fatal("acknowledged cancelled delivery")
	}
}

func TestMemoryExtractionSourceBinding(t *testing.T) {
	mem := &entity.Memory{ID: "bank", TenantID: "t", MemoryType: 3}
	raw := buildRawMessage(9007199254740993, mem.ID, MemoryMessage{AgentID: "a", UserID: "external", UserInput: "hello"})
	before := memorySourceHash(raw, mem, "actor")
	if before == memorySourceHash(raw, mem, "external") {
		t.Fatal("actor not bound")
	}
	raw["content"] = "changed"
	if before == memorySourceHash(raw, mem, "actor") {
		t.Fatal("source changed")
	}
	if sameMemoryExtraction(map[string]any{"source_id": int64(9007199254740993)}, map[string]any{"source_id": int64(9007199254740992)}) {
		t.Fatal("precision loss")
	}
	for _, vectors := range [][]models.EmbeddingData{nil, {{Embedding: []float64{1}}}, {{Embedding: []float64{1}}, {Embedding: []float64{1, 2}}}} {
		if err := validateMemoryExtraction(&entity.MemoryTask{SourceID: 1}, mem, []extractedMemory{{ID: 2, Type: "semantic", Content: "first"}, {ID: 3, Type: "semantic", Content: "second"}}, vectors); err == nil {
			t.Fatal("invalid embeddings")
		}
	}
}
