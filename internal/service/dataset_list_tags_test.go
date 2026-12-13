package service

import (
	"context"
	"errors"
	"reflect"
	"testing"

	"multirag/internal/common"
)

type listTagsMockEngine struct {
	*aggregateTagsMockEngine
	exists bool
	err    error
}

func (e *listTagsMockEngine) ChunkStoreExists(ctx context.Context, base, id string) (bool, error) {
	if base != "multirag_team" || id != teamKB {
		return false, errors.New("wrong dataset scope")
	}
	return e.exists, e.err
}

func TestDatasetServiceListTags(t *testing.T) {
	f := datasetScratch(t)
	store := &listTagsMockEngine{aggregateTagsMockEngine: tagTestStore(t, f)}
	s := NewDatasetService()
	ctx := t.Context()
	if got, code, err := s.ListTags(ctx, teamKB, "owner", store); err != nil || code != 0 || got == nil || len(got) != 0 || len(store.requests) != 0 {
		t.Fatal(got, code, err)
	}
	if _, code, err := s.ListTags(ctx, deniedKB, "owner", store); err == nil || code != common.CodeForbidden {
		t.Fatal(code, err)
	}
	store.err = errors.New("store failure")
	if _, code, err := s.ListTags(ctx, teamKB, "owner", store); !errors.Is(err, store.err) || code != common.CodeServerError {
		t.Fatal(code, err)
	}
	store.exists, store.err = true, nil
	store.rows["multirag_team"] = []map[string]any{{"kb_id": teamKB, "id": "1", "tag_kwd": "a###z###b"}, {"kb_id": teamKB, "id": "2", "tag_kwd": "z"}}
	got, code, err := s.ListTags(ctx, teamKB, "owner", store)
	want := []map[string]any{{"key": "z", "count": 2}, {"key": "a", "count": 1}, {"key": "b", "count": 1}}
	if err != nil || code != 0 || !reflect.DeepEqual(got, want) || len(store.requests) != 1 || !reflect.DeepEqual(store.requests[0].KbIDs, []string{teamKB}) {
		t.Fatal(got, code, err)
	}
}
