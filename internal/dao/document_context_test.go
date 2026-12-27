package dao_test

import (
	"context"
	"errors"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

func TestDocumentTransactionContext(t *testing.T) {
	s := scratch.New(t)
	ctx := t.Context()
	docs := dao.NewDocumentDAO()
	if err := s.DB.AutoMigrate(&entity.Document{}); err != nil {
		t.Fatal(err)
	}
	name := "before"
	row := &entity.Document{ID: "document", KbID: "dataset", CreatedBy: "owner", Name: &name, Type: "pdf", ParserID: "naive", SourceType: "local", ParserConfig: entity.JSONMap{"nested": true}}
	visible := func(want int, label string) {
		t.Helper()
		var count int
		var stored string
		err := s.Read.QueryRowContext(ctx, "SELECT COUNT(*), COALESCE(MAX(name),'') FROM t_ai_documents WHERE id=$1", row.ID).Scan(&count, &stored)
		if err != nil || count != want || stored != label {
			t.Fatalf("committed rows=%d name=%q, want %d/%q: %v", count, stored, want, label, err)
		}
	}
	abort := errors.New("roll back document changes")
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		if err := docs.Create(ctx, tx, row); err != nil {
			return err
		}
		visible(0, "")
		if err := docs.UpdateByID(ctx, tx, row.ID, map[string]any{"name": "after"}); err != nil {
			return err
		}
		got, err := docs.GetByID(ctx, tx, row.ID)
		if err != nil || got.Name == nil || *got.Name != "after" {
			t.Fatalf("read own update: %#v %v", got, err)
		}
		selected, err := docs.GetByIDs(ctx, tx, []string{row.ID, row.ID})
		if err != nil || len(selected) != 1 || selected[0].KbID != row.KbID {
			t.Fatalf("id projection: %#v %v", selected, err)
		}
		_, err = docs.GetByDocumentIDAndDatasetID(ctx, tx.Where("status = ?", "0"), row.ID, row.KbID)
		if !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatalf("ignored query scope: %v", err)
		}
		loaded, err := docs.GetByDocumentIDAndDatasetID(ctx, tx, row.ID, row.KbID)
		if err != nil || loaded.ParserConfig["nested"] != true {
			t.Fatalf("locked document: %#v %v", loaded, err)
		}
		return abort
	})
	if !errors.Is(err, abort) {
		t.Fatal(err)
	}
	visible(0, "")
	if err := docs.Create(ctx, s.DB, row); err != nil {
		t.Fatal(err)
	}
	visible(1, "before")
	cancelled, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := docs.GetByIDs(cancelled, s.DB, []string{row.ID}); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled projection: %v", err)
	}
	if err := docs.UpdateByID(cancelled, s.DB, row.ID, map[string]any{"name": "late"}); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled update: %v", err)
	}
	opts := dao.DocumentListOptions{KbID: row.KbID, Limit: 100}
	if _, _, err := docs.ListByKBIDWithOptions(cancelled, s.DB, "owner", opts); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled count: %v", err)
	}
	if _, err := docs.ListIDsByKBIDWithOptions(cancelled, s.DB, opts, false); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled list: %v", err)
	}
	visible(1, "before")
	if err := s.DB.Transaction(func(tx *gorm.DB) error { return docs.UpdateByID(ctx, tx, row.ID, map[string]any{"name": "committed"}) }); err != nil {
		t.Fatal(err)
	}
	visible(1, "committed")
}
