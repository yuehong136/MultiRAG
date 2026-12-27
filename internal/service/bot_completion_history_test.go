//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package service

import (
	"encoding/json"
	"errors"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	"multirag/internal/entity"
)

func TestChatbotHistory(t *testing.T) {
	for _, raw := range []string{"", "null", "[]", "{}", "not json", `{"messages":42}`} {
		got, err := chatbotHistory(json.RawMessage(raw))
		malformed := raw == "{}" || raw == "not json" || raw == `{"messages":42}`
		if len(got) != 0 || (err != nil) != malformed {
			t.Fatalf("input %q produced %v %v", raw, got, err)
		}
	}
	raw := json.RawMessage(`{"messages":[
        {"role":"assistant","content":"opening"},
        {"role":"system","content":"hidden"},
        {"role":"assistant","content":"opening 2"},
        {"role":"user","content":""}, {"content":"missing role"}, {},
        {"role":"user","content":"What is [ID:0]?"},
        {"role":"system","content":"injected system"},
        {"role":"assistant","content":"Go[ID:0] is compiled.##8$$","prompt":"hidden"},
        {"role":"tool","content":"private"},
        {"role":"user","content":"And Rust?"}
    ]}`)
	got, err := chatbotHistory(raw)
	want := []map[string]any{{"role": "user", "content": "What is [ID:0]?"}, {"role": "assistant", "content": "Go is compiled."}, {"role": "user", "content": "And Rust?"}}
	if err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("invalid projection %#v %v", got, err)
	}
}

func TestChatbotTurnPreservesPriorTurns(t *testing.T) {
	current := &entity.API4Conversation{
		Message:   json.RawMessage(`[{"role":"assistant","content":"hi","created_at":20},{"role":"user","content":"old","id":"a"},{"role":"assistant","content":"prior","id":"a","stamp":9007199254740993}]`),
		Reference: json.RawMessage(`[{"chunks":[{"id":"first"}]}]`),
	}
	for _, id := range []string{"b", "c"} {
		turn := botTurn{askedAt: 22, question: "question " + id, result: ChatbotSSEFrame{MessageID: id, Data: "answer " + id}}
		if id == "c" {
			turn.result.Reference = map[string]any{"chunks": []any{map[string]any{"id": "last"}}}
		}
		if err := turn.appendTo(current); err != nil {
			t.Fatal(err)
		}
	}
	msgs, err := parseMessages(current.Message)
	if err != nil || len(msgs) != 7 || msgs[0]["created_at"] != json.Number("20") || msgs[2]["stamp"] != json.Number("9007199254740993") {
		t.Fatalf("history lost %s", current.Message)
	}
	for n, id := range []string{"b", "c"} {
		q, a := msgs[3+2*n], msgs[4+2*n]
		if q["id"] != id || a["id"] != id || q["role"] != "user" || a["role"] != "assistant" || q["content"] != "question "+id || a["content"] != "answer "+id || q["created_at"] != json.Number("22") || a["created_at"] == nil {
			t.Fatalf("turn %v %v", q, a)
		}
	}
	if string(current.Reference) != `[{"chunks":[{"id":"first"}]},{"chunks":[],"doc_aggs":[]},{"chunks":[{"id":"last"}]}]` {
		t.Fatal(string(current.Reference))
	}
	current.Reference = json.RawMessage(`"invalid"`)
	if err := (botTurn{}).appendTo(current); err == nil {
		t.Fatal("lost malformed references")
	}
}

func TestChatbotStreamProjectsDeltasAndBoundaries(t *testing.T) {
	var frames []ChatbotSSEFrame
	stream := botStream{sessionID: "S", messageID: "M", send: func(f ChatbotSSEFrame) error {
		frames = append(frames, f)
		return nil
	}}
	for _, snapshot := range []AnswerFrame{
		{ReasoningContent: "never expose"},
		{ReasoningContent: "never expose thought", Answer: "go"},
		{ReasoningContent: "never expose thought", Answer: "go"},
		{ReasoningContent: "never expose thought", Answer: "gogo", Reference: map[string]any{"private": true}},
		{ReasoningContent: "never expose thought tail", Answer: "gogo"},
	} {
		if err := stream.receive(snapshot); err != nil {
			t.Fatal(err)
		}
	}
	if err := stream.emit(FlushRemaining(&stream.state)); err != nil {
		t.Fatal(err)
	}
	if len(frames) != 6 || !frames[0].StartToThink || !frames[1].EndToThink || frames[2].Data != "go" || frames[3].Data != "go" || !frames[4].StartToThink || !frames[5].EndToThink {
		t.Fatalf("deltas %#v", frames)
	}
	for _, f := range frames {
		if f.SessionID != "S" || f.MessageID != "M" || f.Final || f.Payload()["final"] != false || len(f.Reference) != 0 || (f.StartToThink || f.EndToThink) && f.Data != "" {
			t.Fatalf("private data leaked %#v", f)
		}
	}
	failed := errors.New("client left")
	stream.send = func(ChatbotSSEFrame) error { return failed }
	if !errors.Is(stream.receive(AnswerFrame{Answer: "gogo!"}), failed) {
		t.Fatal("write failure ignored")
	}
}

func TestWriteChatbotRunEvent(t *testing.T) {
	for _, ev := range []AgentRunEvent{
		{Event: "user_inputs", Data: map[string]any{"tips": "please confirm"}},
		{Event: "message", Data: map[string]any{"content": "hello"}},
		{Event: "workflow_finished", Data: map[string]any{"outputs": "done"}},
	} {
		ev.SessionID = "session"
		ev.MessageID = "msg"
		ev.TaskID = "task"
		ev.CreatedAt = 123
		rec := httptest.NewRecorder()
		if err := WriteChatbotRunEvent(rec, ev); err != nil {
			t.Fatal(err)
		}
		frame := rec.Body.String()
		want, err := json.Marshal(ev)
		if err != nil {
			t.Fatal(err)
		}
		if !rec.Flushed || frame != "data: "+string(want)+"\n\n" || strings.Contains(frame, `"answer"`) {
			t.Fatal(frame)
		}
	}
}

func TestChatbotPrivateReasoningCannotBecomeAnAnswer(t *testing.T) {
	for _, test := range []struct{ typed, inline, want string }{
		{"provider only", "", ""},
		{"", "<think>unfinished", ""},
		{"provider thought", "<think>nested thought</think>gogo", "gogo"},
		{"provider thought", "visible<think>unfinished", "visible"},
	} {
		var public strings.Builder
		var parser ThinkStreamState
		var snapshots AnswerFrame
		var starts, ends int
		stream := botStream{sessionID: "S", messageID: "M", send: func(frame ChatbotSSEFrame) error {
			if frame.StartToThink {
				starts++
			}
			if frame.EndToThink {
				ends++
			}
			if (frame.StartToThink || frame.EndToThink) && frame.Data != "" {
				t.Fatal("thinking markers must not disclose text")
			}
			if starts != ends && frame.Data != "" {
				t.Fatal("private text in public answer")
			}
			public.WriteString(frame.Data)
			return nil
		}}
		snapshots.ReasoningContent = test.typed
		if err := stream.receive(snapshots); err != nil {
			t.Fatal(err)
		}
		for _, r := range test.inline {
			shown, hidden := parser.Feed(string(r))
			snapshots.Answer += shown
			snapshots.ReasoningContent += hidden
			if err := stream.receive(snapshots); err != nil {
				t.Fatal(err)
			}
		}
		parser.Finish()
		if err := stream.emit(FlushRemaining(&stream.state)); err != nil {
			t.Fatal(err)
		}
		if starts == 0 || starts != ends || public.String() != test.want || stream.state.answer != test.want {
			t.Errorf("expected %q, public %q, starts/ends=%d/%d", test.want, public.String(), starts, ends)
		}
	}
}

func TestWriteChatbotRunErrorKeepsSessionAndHidesPrivateData(t *testing.T) {
	for _, kind := range []string{"cancelled", "error"} {
		recorder := httptest.NewRecorder()
		ev := AgentRunEvent{Event: kind, TaskID: "spoof", RunID: "attempt", SessionID: "session", Data: map[string]any{"error": "sensitive"}}
		if err := WriteChatbotRunEvent(recorder, ev); err != nil {
			t.Fatal(err)
		}
		frame := recorder.Body.String()
		var got map[string]any
		if err := json.Unmarshal([]byte(strings.TrimPrefix(frame, "data: ")), &got); err != nil || got["task_id"] != "session" || got["session_id"] != "session" || got["run_id"] != "attempt" || got["event"] != "error" || strings.Contains(frame, "sensitive") || strings.Contains(frame, "spoof") {
			t.Fatal(frame, err)
		}
	}
}
