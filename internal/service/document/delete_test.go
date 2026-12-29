package document

import (
	"context"
	"errors"
	"reflect"
	"testing"

	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

func TestDocumentDeleteSelectionNeverBroadensAnEmptyList(t *testing.T) {
	for _, test := range []struct {
		ids []string
		all bool
	}{
		{nil, false}, {[]string{}, true}, {[]string{"a"}, true},
		{[]string{""}, false}, {[]string{" a"}, false}, {[]string{"a\n"}, false},
	} {
		if _, err := normalizedDocumentDeleteIDs(test.ids, test.all); !errors.Is(err, ErrInvalidDocumentDeleteRequest) {
			t.Fatalf("selection accepted: %#v", test)
		}
	}
	if ids, err := normalizedDocumentDeleteIDs([]string{}, false); err != nil || ids == nil || len(ids) != 0 {
		t.Fatal("explicit [] changed meaning", ids, err)
	}
	if ids, err := normalizedDocumentDeleteIDs(nil, true); err != nil || ids != nil {
		t.Fatal("delete_all rejected", err)
	}
	if ids, err := normalizedDocumentDeleteIDs([]string{"z", "a", "z", "b"}, false); err != nil || !reflect.DeepEqual(ids, []string{"a", "b", "z"}) {
		t.Fatal(ids, err)
	}
	if _, err := NewDocumentDeleteService(nil, nil, nil, nil).DeleteDocuments(context.Background(), "dataset", "user", []string{}, false); !errors.Is(err, ErrDocumentDeleteRetryable) {
		t.Fatal("empty selection skipped authorization", err)
	}
}

func TestDocumentDeleteSnapshotRejectsReplacementProducer(t *testing.T) {
	canceled, running, message := "2", "1", coresvc.TaskCancelMarker
	before := []entity.Document{{ID: "document", KbID: "dataset", ChunkNum: 2, TokenNum: 7}}
	after := []entity.Document{{ID: "document", KbID: "dataset", ChunkNum: 2, TokenNum: 7, Run: &canceled}}
	if !sameDeleteDocuments(before, after) {
		t.Fatal("cancellation changed identity")
	}
	after[0].Run = &running
	if sameDeleteDocuments(before, after) {
		t.Fatal("replacement work accepted")
	}
	after[0].Run = &canceled
	after[0].TokenNum++
	if sameDeleteDocuments(before, after) {
		t.Fatal("changed ledger accepted")
	}
	old := []entity.Task{{ID: "old-task", DocID: "document"}}
	current := []entity.Task{{ID: "old-task", DocID: "document", Progress: -1, ProgressMsg: &message}}
	if !sameDeleteTasks(old, current) {
		t.Fatal("canceled producer rejected")
	}
	current[0].ID = "replacement"
	if sameDeleteTasks(old, current) {
		t.Fatal("replacement token accepted")
	}
}

func TestDocumentDeleteFailureKeepsSecretsOutOfResponse(t *testing.T) {
	secret := errors.New("provider response includes secret-placeholder")
	err := documentDeleteError("object deletion failed", secret)
	if err.Error() != ErrDocumentDeleteRetryable.Error()+": object deletion failed" || !errors.Is(err, secret) || !errors.Is(err, ErrDocumentDeleteRetryable) {
		t.Fatal("error lost cause or exposed raw provider body", err)
	}
}
