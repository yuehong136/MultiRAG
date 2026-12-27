package service

import (
	"reflect"
	"testing"
)

func TestChatDeleteSelection(t *testing.T) {
	ids, warnings := checkDuplicateChatIDs([]string{" a ", "b", "b", "a", "a", " ", ""})
	if !reflect.DeepEqual(ids, []string{"a", "b"}) || !reflect.DeepEqual(warnings, []string{"Duplicate chat ids: a", "Duplicate chat ids: b"}) {
		t.Fatal(ids, warnings)
	}
	// None of these inputs may reach the database.
	s := &ChatService{}
	for _, ids := range [][]string{nil, {}, {" ", ""}} {
		got, err := s.BulkDeleteChats(t.Context(), "owner", &BulkDeleteChatsRequest{IDs: ids})
		if err != nil || len(got) != 0 {
			t.Fatal(got, err)
		}
	}
	if _, err := s.BulkDeleteChats(t.Context(), "owner", &BulkDeleteChatsRequest{IDs: []string{}, DeleteAll: true}); err == nil {
		t.Fatal("ambiguous selection fell through to delete_all")
	}
}
