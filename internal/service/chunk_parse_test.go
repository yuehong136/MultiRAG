package service

import (
	"testing"

	"multirag/internal/entity"
)

func TestParseDigestPreservesLeadingZeros(t *testing.T) {
	doc := &entity.Document{ID: "doc-26", KbID: "digest-fixture", ParserID: "naive", ParserConfig: entity.JSONMap{}}
	tasks, err := (&ChunkService{}).buildParseTasks(t.Context(), doc, "unused", "unused", 0)
	if err != nil || len(tasks) != 1 {
		t.Fatal(tasks, err)
	}
	// Python xxhash.xxh64.hexdigest() of the frozen Go producer's serialized fields.
	const expected = "004b28002053563c"
	if tasks[0].Digest == nil || *tasks[0].Digest != expected || parseTaskMessage(tasks[0])["digest"] != expected {
		t.Fatal(tasks[0])
	}
}
