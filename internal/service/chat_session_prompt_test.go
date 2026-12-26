package service

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"
)

func TestSessionAnswerKeepsDecoratedFinalAndCurrentQuestion(t *testing.T) {
	content := []any{
		map[string]any{"type": "text", "text": "Current"},
		map[string]any{"type": "image_url", "image_url": "hidden-image"},
		map[string]any{"type": "text", "text": "question"},
	}
	references := map[string]any{"chunks": []map[string]any{{"id": "c", "document_id": "d", "content": "source"}}, "doc_aggs": []map[string]any{{"doc_id": "d", "count": 1}}}
	frame := AnswerFrame{Answer: "Partial", Reference: answerReference(nil)}
	partial := sessionAnswer(frame, "msg", "session", "chat", nil, 0)
	if partial["answer"] != "Partial" || partial["final"] != false || partial["prompt"] != nil || partial["created_at"] != nil {
		t.Fatal(partial)
	}
	frame.Final = true
	frame.Answer = "Decorated [1]"
	frame.Reference = references
	frame.Audio = []byte("audio")
	final := sessionAnswer(frame, "msg", "session", "chat", content, 123)
	if final["answer"] != frame.Answer || final["final"] != true || final["session_id"] != "session" || final["chat_id"] != "chat" || final["id"] != "msg" || final["created_at"] != int64(123) || final["prompt"] != "\n\n### Query:\nCurrent\nquestion" || !reflect.DeepEqual(final["reference"], references) || !reflect.DeepEqual(final["audio_binary"], frame.Audio) {
		t.Fatal(final)
	}
	if reflect.DeepEqual(partial["reference"], final["reference"]) {
		t.Fatal("old frame acquired final citations")
	}
	frame.Audio = nil
	plain := sessionAnswer(frame, "msg", "", "", "plain", 123)
	encoded, err := json.Marshal(plain)
	if err != nil || !strings.Contains(string(encoded), `"audio_binary":null`) || plain["prompt"] != "\n\n### Query:\nplain" || plain["chat_id"] != nil {
		t.Fatal(plain, err)
	}
}
