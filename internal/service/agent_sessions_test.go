package service

import (
	"encoding/json"
	"testing"
	"time"

	"multirag/internal/dao"
	"multirag/internal/entity"
)

func TestAgentSessionNormalizationPreservesStoredContract(t *testing.T) {
	message := json.RawMessage(`[{"role":"assistant","prompt":"starter-private"},{"role":"user","prompt":"private-user"},{"role":"assistant","prompt":"private-answer","content":"answer","large_id":9007199254740993}]`)
	reference := json.RawMessage(`[{"chunks":{"17":{"chunk_id":0,"id":"fallback","content_with_weight":"","content":"fallback","doc_type":"image","doc_type_kwd":["image"],"position_int":[[0,1,2]],"kb_id":9007199254740993},"2":"legacy-id","3":0,"4":null,"5":false,"6":[],"7":1.2,"8":"  "}}]`)
	session := &dao.AgentSession{API4Conversation: entity.API4Conversation{ID: "session", DialogID: "agent", Message: message, Reference: reference, Tokens: 9007199254740993}, DSL: json.RawMessage(`{"model_id":9007199254740993}`)}
	beforeMessage, beforeReference := string(message), string(reference)
	result, err := normalizeAgentSession(session, true)
	if err != nil {
		t.Fatal(err)
	}
	if result["agent_id"] != "agent" || result["tokens"] != json.Number("9007199254740993") {
		t.Fatal(result)
	}
	for _, key := range []string{"message", "reference", "dialog_id"} {
		if _, ok := result[key]; ok {
			t.Fatal("storage alias leaked", key)
		}
	}
	messages := result["messages"].([]map[string]any)
	for _, message := range messages {
		if _, ok := message["prompt"]; ok {
			t.Fatal("prompt leaked")
		}
	}
	refs := messages[2]["reference"].([]map[string]any)
	if len(refs) != 3 {
		t.Fatal("primitive normalization", refs)
	}
	mapped := refs[0]
	if mapped["citation_id"] != "17" || mapped["id"] != json.Number("0") || mapped["content"] != "" || mapped["doc_type"] != "image" || mapped["dataset_id"] != json.Number("9007199254740993") {
		t.Fatal(mapped)
	}
	if refs[1]["id"] != "legacy-id" || refs[2]["id"] != json.Number("0") || refs[2]["content"] != "0" {
		t.Fatal(refs)
	}
	if result["dsl"].(map[string]any)["model_id"] != json.Number("9007199254740993") {
		t.Fatal(result["dsl"])
	}
	if string(message) != beforeMessage || string(reference) != beforeReference {
		t.Fatal("mutated storage")
	}
	result, err = normalizeAgentSession(session, false)
	if err != nil {
		t.Fatal(err)
	}
	if _, ok := result["dsl"]; ok {
		t.Fatal("dsl=false ignored")
	}
}

func TestAgentSessionReferenceAlignmentAndValidation(t *testing.T) {
	session := &dao.AgentSession{API4Conversation: entity.API4Conversation{Message: json.RawMessage(`[{"role":"assistant"},{"role":"user"},{"role":"assistant"},{"role":"user"},{"role":"assistant"}]`), Reference: json.RawMessage(`{"10":{"reference":["later"]},"2":{"chunks":["earlier"]}}`)}}
	result, err := normalizeAgentSession(session, true)
	if err != nil {
		t.Fatal(err)
	}
	messages := result["messages"].([]map[string]any)
	for i, want := range map[int]string{2: "earlier", 4: "later"} {
		if got := messages[i]["reference"].([]map[string]any)[0]["id"]; got != want {
			t.Fatal(got, want)
		}
	}
	for _, bad := range []string{`{}`, `[null]`, `[1]`, `[`} {
		session.Message = json.RawMessage(bad)
		if _, err := normalizeAgentSession(session, true); err == nil {
			t.Fatalf("invalid stored messages accepted: %s", bad)
		}
	}
	session.Message = json.RawMessage(`[]`)
	session.Reference = json.RawMessage(`{"bad":{"chunks":[]}}`)
	if _, err := normalizeAgentSession(session, true); err == nil {
		t.Fatal("invalid turn reference accepted")
	}
	session.Reference = json.RawMessage(`[]`)
	result, err = normalizeAgentSession(session, true)
	if err != nil || len(result["messages"].([]map[string]any)) != 0 {
		t.Fatal(result, err)
	}
}

func TestAgentSessionDateRangesAndValidation(t *testing.T) {
	start, err := parseAgentSessionDate("2026-10-29", false)
	if err != nil {
		t.Fatal(err)
	}
	end, err := parseAgentSessionDate("2026-10-29", true)
	if err != nil || !end.Equal(start.AddDate(0, 0, 1).Add(-time.Nanosecond)) {
		t.Fatal(end, err)
	}
	offsetDate, err := parseAgentSessionDate("2026-10-29T16:00:00-04:00", false)
	if err != nil || offsetDate.Location() != time.Local || !offsetDate.Equal(time.Date(2026, 10, 29, 20, 0, 0, 0, time.UTC)) {
		t.Fatal("offset date not normalized to local wall time", offsetDate, err)
	}
	for _, valid := range []string{"", "2026-10-29T23:59:59.999999+08:00", "2026-10-29 12:30:40", "2026-10-29T12:00:00"} {
		if _, err := parseAgentSessionDate(valid, false); err != nil {
			t.Fatal(valid, err)
		}
	}
	for _, bad := range []string{"bad", "2026-02-30", "2026-10-29T12:00:00+", "2026-10-29T00:00:00Zjunk"} {
		if _, err := parseAgentSessionDate(bad, false); err == nil {
			t.Fatal(bad)
		}
	}
	for _, raw := range []json.RawMessage{json.RawMessage(`null`), json.RawMessage(`{"chunks":[]}`)} {
		if _, err := decodeAgentSessionJSON(raw); err != nil {
			t.Fatal(err)
		}
	}
}

func TestAgentSessionSparseListCitationsKeepSourcePositions(t *testing.T) {
	for _, raw := range []string{`[null,"legacy",false,0]`, `["first",[],"third",null]`} {
		decoded, err := decodeAgentSessionJSON(json.RawMessage(raw))
		if err != nil {
			t.Fatal(err)
		}
		refs := normalizeAgentReferenceChunks(decoded)
		switch raw {
		case `[null,"legacy",false,0]`:
			if len(refs) != 2 || refs[0]["citation_id"] != "1" || refs[1]["citation_id"] != "3" || refs[1]["id"] != json.Number("0") {
				t.Fatal(refs)
			}
		default:
			if len(refs) != 2 || refs[0]["citation_id"] != "0" || refs[1]["citation_id"] != "2" {
				t.Fatal(refs)
			}
		}
	}
	decoded, _ := decodeAgentSessionJSON(json.RawMessage(`["first",0,null]`))
	refs := normalizeAgentReferenceChunks(decoded)
	for _, ref := range refs {
		if _, exists := ref["citation_id"]; exists {
			t.Fatal("contiguous legacy shape changed", refs)
		}
	}
}

func TestAgentSessionAppendPreservesHistoryAndReferences(t *testing.T) {
	session := entity.API4Conversation{Message: json.RawMessage(`[{"role":"assistant","content":"hi","n":9007199254740993}]`), Reference: json.RawMessage(`{}`)}
	question, err := agentTurnQuestion(&AgentRunRequest{Resume: map[string]any{"answer": "yes"}})
	if err != nil || question != `{"answer":"yes"}` {
		t.Fatal(question, err)
	}
	messages := []map[string]any{{"start_to_think": true}, {"content": "plan", "end_to_think": true}, {"content": "answer"}}
	if err = appendAgentTurn(&session, question, "mid", messages, map[string]any{"chunks": []any{map[string]any{"id": "chunk"}}}, nil); err != nil {
		t.Fatal(err)
	}
	if err = appendAgentTurn(&session, "next", "m2", []map[string]any{{"content": "ok"}}, nil, nil); err != nil {
		t.Fatal(err)
	}
	result, err := normalizeAgentSession(&dao.AgentSession{API4Conversation: session}, false)
	if err != nil {
		t.Fatal(err)
	}
	current := result["messages"].([]map[string]any)
	if len(current) != 5 || current[0]["n"] != json.Number("9007199254740993") || current[1]["content"] != question || current[2]["id"] != "mid" || current[2]["content"] != "<think>plan</think>answer" || current[4]["content"] != "ok" {
		t.Fatal(current)
	}
	var refs []map[string]any
	if err = json.Unmarshal(session.Reference, &refs); err != nil || len(refs) != 2 || len(refs[0]["chunks"].([]any)) != 1 || len(refs[1]["chunks"].([]any)) != 0 {
		t.Fatal(refs, err)
	}
	session.Reference = json.RawMessage(`"malformed"`)
	if err = appendAgentTurn(&session, "next", "m3", messages, nil, nil); err == nil {
		t.Fatal("overwrote malformed session")
	}
}

func TestAgentWorkflowOutputsAndSessionDownloads(t *testing.T) {
	attachment := map[string]any{"doc_id": "doc", "filename": "report.txt", "mime_type": "text/plain", "url": "/api/v1/agents/attachments/doc/download", "content": "private bytes"}
	messages := []map[string]any{
		{"content": "", "downloads": []map[string]any{attachment}},
		{"content": "Ready", "downloads": []any{attachment}},
	}
	content, downloads := agentTurnContent(messages)
	outputs, ok := workflowOutputs(content, downloads).(map[string]any)
	if !ok || outputs["content"] != "Ready" || len(outputs["downloads"].([]map[string]any)) != 1 || downloads[0]["doc_id"] != "doc" || downloads[0]["content"] != nil {
		t.Fatalf("outputs=%v", outputs)
	}
	if workflowOutputs(content, nil) != "Ready" {
		t.Fatal("plain workflow output changed")
	}
	var session entity.API4Conversation
	if err := appendAgentTurn(&session, "question", "answer", messages, nil, nil); err != nil {
		t.Fatal(err)
	}
	result, err := normalizeAgentSession(&dao.AgentSession{API4Conversation: session}, false)
	if err != nil {
		t.Fatal(err)
	}
	history := result["messages"].([]map[string]any)
	files, _ := history[1]["downloads"].([]any)
	if len(history) != 2 || history[0]["downloads"] != nil || history[1]["content"] != "Ready" || len(files) != 1 || files[0].(map[string]any)["doc_id"] != "doc" || files[0].(map[string]any)["content"] != nil {
		t.Fatalf("session=%v", history)
	}
}
