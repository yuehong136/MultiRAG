package service

import (
	"context"
	"errors"
	"reflect"
	"testing"

	"multirag/internal/common"
	"multirag/internal/engine"
)

type renameTagMockEngine struct {
	engine.DocEngine
	calls             int
	condition, change map[string]any
	base, id          string
	err               error
}

func (e *renameTagMockEngine) UpdateChunks(ctx context.Context, condition, change map[string]any, base, id string) error {
	e.calls++
	e.condition, e.change, e.base, e.id = condition, change, base, id
	return e.err
}

func TestDatasetServiceRenameTag(t *testing.T) {
	datasetScratch(t)
	s := NewDatasetService()
	store := &renameTagMockEngine{}
	ctx := t.Context()
	for _, bad := range []string{deniedKB, "invalid", "00000000-0000-0000-0000-000000000000"} {
		if _, code, err := s.RenameTag(ctx, bad, "owner", "a", "b", store); err == nil || code == 0 || store.calls != 0 {
			t.Fatal(bad, code, err)
		}
	}
	got, code, err := s.RenameTag(ctx, tagUUID, "owner", " old-tag ", "new-tag ", store)
	if err != nil || code != 0 || got["from"] != "old-tag" || got["to"] != "new-tag" || store.calls != 1 || store.base != "multirag_owner" || store.id != tagKB {
		t.Fatal(got, code, err, store)
	}
	if !reflect.DeepEqual(store.condition, map[string]any{"tag_kwd": "old-tag", "kb_id": tagKB}) || !reflect.DeepEqual(store.change, map[string]any{"remove": map[string]any{"tag_kwd": "old-tag"}, "add": map[string]any{"tag_kwd": "new-tag"}}) {
		t.Fatal(store.condition, store.change)
	}
	store.err = errors.New("boom")
	if _, code, err := s.RenameTag(ctx, teamKB, "owner", "old", "new", store); !errors.Is(err, store.err) || code != common.CodeServerError || store.base != "multirag_team" {
		t.Fatal(code, err, store)
	}
}
