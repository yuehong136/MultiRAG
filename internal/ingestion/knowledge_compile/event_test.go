package knowledgecompile

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestCompilationEvent(t *testing.T) {
	e := Event{TenantID: "tenant", DatasetID: "kb", DocID: "doc", Seq: 1, Timestamp: 8888}
	for _, kind := range []string{EventCompleted, EventDeleted} {
		e.EventType = kind
		data, err := json.Marshal(e)
		if err != nil {
			t.Fatal(err)
		}
		if got, err := ParseEvent(e.Subject(), data); err != nil || got != e {
			t.Fatal(got, err)
		}
		if _, err := ParseEvent("tasks.MULTIRAG", data); err == nil {
			t.Fatal("wrong subject")
		}
		if err := e.Publish(t.Context(), nil); err == nil {
			t.Fatal("missing queue")
		}
	}
	for _, s := range []string{"", "{}", "null", strings.Repeat(" ", 4097), `{"event_type":"doc_completed","tenant_id":"t","ts":77,"doc_id":"d","dataset_id":"b","seq":0}`} {
		if _, err := ParseEvent(SubjectCompleted, []byte(s)); err == nil {
			t.Fatal("accepted bad event")
		}
	}
}
