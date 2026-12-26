package runtime

import (
	"encoding/json"
	"testing"
	"time"
)

func TestCanvasCheckpointPreservesExactNumbers(t *testing.T) {
	const exact = "9007199254740993"
	state := NewCanvasState("run", "task")
	state.SetVar("model", "id", json.Number(exact))
	state.SetSys("model_id", json.Number(exact))
	state.SetGlobal("exact", json.Number(exact))
	raw, err := json.Marshal(state)
	if err != nil {
		t.Fatal(err)
	}
	restored := NewCanvasState("", " ")
	if err := json.Unmarshal(raw, restored); err != nil {
		t.Fatal(err)
	}
	value, err := restored.GetVar("model@id")
	if err != nil {
		t.Fatal(err)
	}
	for name, value := range map[string]any{"output": value, "sys": restored.GetSys("model_id"), "global": restored.Globals["exact"]} {
		number, ok := value.(json.Number)
		if !ok || number.String() != exact {
			t.Fatalf("%s rounded: %v (%T)", name, value, value)
		}
	}
}

func TestCanvasState_SetRetrievalReferencesMergesCalls(t *testing.T) {
	t.Parallel()

	state := NewCanvasState("run-1", "task-1")
	state.SetRetrievalReferences(
		[]map[string]any{{"id": "chunk-1"}},
		[]map[string]any{{"doc_name": "doc-1", "count": 1}},
	)
	state.SetRetrievalReferences(
		[]map[string]any{
			{"id": "chunk-1", "content": "duplicate"},
			{"id": "chunk-2"},
			{"content": "chunk without an ID"},
		},
		[]map[string]any{
			{"doc_name": "doc-1", "count": 99},
			{"doc_name": "doc-2", "count": 2},
			{"doc_name": "", "count": 3},
		},
	)

	chunks := state.GetRetrievalChunks()
	if len(chunks) != 3 {
		t.Fatalf("chunks length = %d, want 3", len(chunks))
	}
	if chunks[0]["id"] != "chunk-1" || chunks[1]["id"] != "chunk-2" {
		t.Errorf("chunk IDs = [%v %v], want [chunk-1 chunk-2]", chunks[0]["id"], chunks[1]["id"])
	}
	if chunks[2]["content"] != "chunk without an ID" {
		t.Errorf("chunk without ID was not retained: %#v", chunks[2])
	}

	docAggs := state.GetRetrievalDocAggs()
	if len(docAggs) != 2 {
		t.Fatalf("doc_aggs length = %d, want 2", len(docAggs))
	}
	firstDoc := docAggs["doc-1"]
	if firstDoc["count"] != 1 {
		t.Errorf("doc_aggs[doc-1].count = %v, want first value 1", firstDoc["count"])
	}
	if _, ok := docAggs["doc-2"]; !ok {
		t.Error("doc_aggs missing doc-2 from the second call")
	}
	if _, ok := docAggs[""]; ok {
		t.Error("doc_aggs retained an empty document name")
	}
}

func TestCanvasState_GetRetrievalReferenceReturnsFrontendPayload(t *testing.T) {
	t.Parallel()

	state := NewCanvasState("run-1", "task-1")
	if state.GetRetrievalReference() != nil {
		t.Fatal("empty run should not carry reference data")
	}
	state.SetRetrievalReferences(
		[]map[string]any{{"id": "chunk-1", "document_name": "Doc 1"}},
		[]map[string]any{{"doc_name": "Doc 1", "doc_id": "doc-1", "count": 1}},
	)

	reference := state.GetRetrievalReference()
	chunks, _ := reference["chunks"].([]any)
	if len(chunks) != 1 {
		t.Fatalf("chunks length = %d, want 1", len(chunks))
	}
	docAggs, _ := reference["doc_aggs"].([]any)
	if len(docAggs) != 1 {
		t.Fatalf("doc_aggs length = %d, want 1", len(docAggs))
	}
	if reference["total"] != 1 {
		t.Fatalf("total = %v, want 1", reference["total"])
	}
}

func TestCanvasStateEnsuresSysDateOnRestore(t *testing.T) {
	state := NewCanvasState("run", "task")
	if _, err := time.Parse(time.DateTime, state.GetSys("date").(string)); err != nil {
		t.Fatal(err)
	}
	for _, value := range []any{nil, " ", "2026-07-14 03:04:05"} {
		state.SetSys("date", value)
		b, err := json.Marshal(state)
		if err != nil {
			t.Fatal(err)
		}
		var resumed CanvasState
		if err := json.Unmarshal(b, &resumed); err != nil {
			t.Fatal(err)
		}
		date, ok := resumed.GetSys("date").(string)
		if !ok || date == "" {
			t.Fatal("missing restored date")
		}
		if _, err := time.Parse(time.DateTime, date); err != nil {
			t.Fatal(err)
		}
		resumed.EnsureSysDate()
		if resumed.GetSys("date") != date || (value == "2026-07-14 03:04:05" && date != value) {
			t.Fatal("existing date changed")
		}
	}
}
