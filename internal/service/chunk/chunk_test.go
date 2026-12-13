package chunk

import (
	"context"
	"errors"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/service"
	"testing"
)

// Embedding the engine keeps unexpected operations loud on the nil test double.
type parseTestDocEngine struct{ engine.DocEngine }

func (*parseTestDocEngine) RunSQL(context.Context, string, string, []string, string) ([]map[string]interface{}, error) {
	return nil, errors.New("unexpected SQL during chunk management")
}

var _ engine.DocEngine = (*parseTestDocEngine)(nil)

func TestParseDigestPreservesLeadingZeros(t *testing.T) {
	doc := &entity.Document{ID: "doc-26", KbID: "digest-fixture", ParserID: "naive", ParserConfig: entity.JSONMap{}}
	tasks, err := service.BuildDocumentParseTasks(t.Context(), doc, "unused", "unused", 0)
	if err != nil || len(tasks) != 1 {
		t.Fatal(tasks, err)
	}
	// Python xxhash.xxh64.hexdigest() of the frozen Go producer's serialized fields.
	const expected = "004b28002053563c"
	if tasks[0].Digest == nil || *tasks[0].Digest != expected || service.DocumentParseTaskMessage(tasks[0])["digest"] != expected {
		t.Fatal(tasks[0])
	}
}
