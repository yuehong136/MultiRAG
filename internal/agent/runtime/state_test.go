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

func TestCanvasStateConversationHistory(t *testing.T) {
	t.Parallel()
	state := NewCanvasState("run-history", "task-history")
	state.AppendHistory("user", "previous question")
	state.AppendHistory("assistant", map[string]any{"content": "previous answer"})
	state.AppendCurrentUser("current question")
	state.AppendSysHistory("user: previous question")
	state.AppendSysHistory("assistant: {'content': 'previous answer'}")
	state.AppendSysHistory("user: current question")

	prior := state.PriorHistorySnapshot()
	if len(prior) != 2 {
		t.Fatalf("prior history length = %d, want 2", len(prior))
	}
	if got := prior[1]["content"]; got != "previous answer" {
		t.Fatalf("prior assistant content = %v, want previous answer", got)
	}
	if got := state.SysHistorySnapshot(); len(got) != 3 || got[2] != "user: current question" {
		t.Fatalf("sys.history = %#v", got)
	}
}

func TestCanvasStatePriorHistoryPreservesPersistedUser(t *testing.T) {
	t.Parallel()
	state := NewCanvasState("run-history", "task-history")
	state.AppendHistory("user", "persisted unanswered question")

	prior := state.PriorHistorySnapshot()
	if len(prior) != 1 || prior[0]["content"] != "persisted unanswered question" {
		t.Fatalf("prior history = %#v, want persisted user turn", prior)
	}

	state.AppendCurrentUser("current question")
	prior = state.PriorHistorySnapshot()
	if len(prior) != 1 || prior[0]["content"] != "persisted unanswered question" {
		t.Fatalf("prior history = %#v, want only current user excluded", prior)
	}
}

func TestCanvasStateIncrementConversationTurns(t *testing.T) {
	t.Parallel()
	state := NewCanvasState("run-turns", "task-turns")

	state.IncrementConversationTurns()
	if got := state.Sys["conversation_turns"]; got != 1 {
		t.Fatalf("conversation_turns = %#v, want 1", got)
	}
	state.IncrementConversationTurns()
	if got := state.Sys["conversation_turns"]; got != 2 {
		t.Fatalf("conversation_turns = %#v, want 2", got)
	}

	state.Sys["conversation_turns"] = float64(4)
	state.IncrementConversationTurns()
	if got := state.Sys["conversation_turns"]; got != float64(5) {
		t.Fatalf("JSON conversation_turns = %#v, want float64(5)", got)
	}
}

func TestCanvasStateHistorySnapshotsDeepCopyPayload(t *testing.T) {
	t.Parallel()
	payload := map[string]any{
		"content":  "answer",
		"nil":      nil,
		"nil_map":  map[string]any(nil),
		"nil_list": []any(nil),
		"metadata": map[string]any{
			"tags": []any{"one", map[string]any{"name": "nested"}},
		},
	}
	state := NewCanvasState("run-copy", "task-copy")
	state.AppendHistory("assistant", payload)

	snapshot := state.HistorySnapshot()
	snapshotPayload := snapshot[0]["payload"].(map[string]any)
	metadata := snapshotPayload["metadata"].(map[string]any)
	tags := metadata["tags"].([]any)
	metadata["new"] = true
	tags[0] = "changed"
	tags[1].(map[string]any)["name"] = "changed"

	unchanged := state.HistorySnapshot()[0]["payload"].(map[string]any)
	unchangedMetadata := unchanged["metadata"].(map[string]any)
	unchangedTags := unchangedMetadata["tags"].([]any)
	if unchanged["nil"] != nil || unchanged["nil_map"].(map[string]any) != nil || unchanged["nil_list"].([]any) != nil {
		t.Fatalf("nil values were not preserved: %#v", unchanged)
	}
	if _, exists := unchangedMetadata["new"]; exists || unchangedTags[0] != "one" || unchangedTags[1].(map[string]any)["name"] != "nested" {
		t.Fatalf("snapshot mutation leaked into state: %#v", unchanged)
	}

	payload["metadata"].(map[string]any)["source"] = "caller mutation"
	unchanged = state.HistorySnapshot()[0]["payload"].(map[string]any)
	if _, exists := unchanged["metadata"].(map[string]any)["source"]; exists {
		t.Fatalf("caller mutation leaked into state: %#v", unchanged)
	}
}

func TestCanvasStateMemoryIsSeparateFromHistory(t *testing.T) {
	t.Parallel()
	state := NewCanvasState("run-memory", "task-memory")
	state.AppendMemory("question", "answer", "used search")

	if len(state.HistorySnapshot()) != 0 {
		t.Fatalf("memory polluted history: %#v", state.HistorySnapshot())
	}
	memory := state.MemorySnapshot()
	if len(memory) != 1 || memory[0]["summary"] != "used search" {
		t.Fatalf("memory = %#v", memory)
	}
}

func TestCanvasStateCheckpointRetainsCurrentRequestAndPriorMemory(t *testing.T) {
	t.Parallel()
	old := NewCanvasState("same", "task")
	old.AppendCurrentUser("same question")
	old.AppendMemory("query", "answer", "lookup")
	old.SetSys("user_id", "old")
	old.SetSys("query", "old")
	old.SetSys("files", []string{"old file"})
	old.SetSys("conversation_turns", json.Number("3"))
	old.SetVar("loop", "index", 1)
	data, err := json.Marshal(old)
	if err != nil {
		t.Fatal(err)
	}
	restored := &CanvasState{}
	if err = json.Unmarshal(data, restored); err != nil {
		t.Fatal(err)
	}
	if len(restored.PriorHistorySnapshot()) != 0 || len(restored.MemorySnapshot()) != 1 {
		t.Fatal("checkpoint lost current user marker or memory")
	}
	request := NewCanvasState("same", "task")
	request.SetHistory(restored.HistorySnapshot())
	request.SetMemory(restored.MemorySnapshot())
	request.AppendCurrentUser("same question")
	request.SetSys("user_id", "new")
	request.SetSys("query", "new")
	request.SetSys("conversation_turns", restored.GetSys("conversation_turns"))
	request.IncrementConversationTurns()
	request.SetSysHistory([]any{"user: earlier"})
	request.AppendSysHistory("user: current")
	if err = request.RestoreCheckpoint(restored); err != nil {
		t.Fatal(err)
	}
	if request.GetSys("user_id") != "new" || request.GetSys("query") != "new" || request.GetSys("files") != nil || request.GetSys("conversation_turns") != int64(4) || len(request.SysHistorySnapshot()) != 2 {
		t.Fatalf("stale system state: %v", request.Sys)
	}
	if prior := request.PriorHistorySnapshot(); len(prior) != 1 || prior[0]["content"] != "same question" {
		t.Fatal(prior)
	}
	if index, _ := request.GetVar("loop@index"); index != json.Number("1") {
		t.Fatal("missing loop state", index)
	}
	request.SetVar("loop", "index", 2)
	if err = request.RestoreCheckpoint(restored); err != nil {
		t.Fatal(err)
	}
	if index, _ := request.GetVar("loop@index"); index != 2 {
		t.Fatal("checkpoint replayed twice", index)
	}
}

func TestCanvasStateHistoryWithoutMarkerKeepsLastQuestion(t *testing.T) {
	state := &CanvasState{}
	if err := json.Unmarshal([]byte("{\"history\":[{\"role\":\"user\",\"content\":\"ask\"}]}"), state); err != nil {
		t.Fatal(err)
	}
	if len(state.PriorHistorySnapshot()) != 1 {
		t.Fatal("legacy checkpoint lost last user")
	}
	state.SetSysHistory([]any{map[string]any{"content": "saved"}})
	state.SysHistorySnapshot()[0].(map[string]any)["content"] = "changed"
	sys, _, _ := state.SnapshotNamespaces()
	sys["history"].([]any)[0].(map[string]any)["content"] = "again"
	if state.SysHistorySnapshot()[0].(map[string]any)["content"] != "saved" {
		t.Fatal("mutated shared history")
	}
}

func TestResumeRestoresProgressWithoutChangingAgentOrSession(t *testing.T) {
	for _, raw := range []string{`{"run_id":"older","task_id":"old-canvas","outputs":{"begin":{"input":"saved"}}}`, `{"run_id":"other","session_id":"different","sys":{"agent_id":"not-mine","session_id":"wrong","user_id":"forged"},"outputs":{"begin":{"input":"saved"}}}`} {
		var saved CanvasState
		if err := json.Unmarshal([]byte(raw), &saved); err != nil {
			t.Fatal(err)
		}
		state := NewCanvasState("attempt", "session")
		state.SetSys("agent_id", "canvas")
		state.SetSys("session_id", "session")
		state.SetSys("user_id", "actor")
		if err := state.RestoreCheckpoint(&saved); err != nil {
			t.Fatal(err)
		}
		state.SetSys("session_id", "spoof")
		if state.SessionID != "session" || state.RunID != "attempt" || state.GetSys("session_id") != "session" || state.GetSys("agent_id") != "canvas" || state.GetSys("user_id") != "actor" {
			t.Fatal("checkpoint replaced authorized identity")
		}
		if got, _ := state.GetVar("begin@input"); got != "saved" {
			t.Fatal(got)
		}
		b, err := json.Marshal(state)
		if err != nil {
			t.Fatal(err)
		}
		var snapshot map[string]any
		if err := json.Unmarshal(b, &snapshot); err != nil || snapshot["session_id"] != "session" || snapshot["task_id"] != nil {
			t.Fatal(string(b), err)
		}
	}
}
