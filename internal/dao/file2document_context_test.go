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

func TestFileMappingTransactionContext(t *testing.T) {
	s := scratch.New(t)
	ctx := t.Context()
	if err := s.DB.AutoMigrate(&entity.File2Document{}, &entity.File{}, &entity.Document{}, &entity.Knowledgebase{}); err != nil {
		t.Fatal(err)
	}
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	links := dao.NewFile2DocumentDAO()
	file := &entity.File{ID: "file", TenantID: "owner", Name: "source", CreatedBy: "owner", Type: "doc"}
	doc := &entity.Document{ID: "doc", KbID: "dataset", CreatedBy: "owner", Type: "pdf", ParserID: "naive", ParserConfig: entity.JSONMap{}}
	mapping := &entity.File2Document{ID: "link", FileID: &file.ID, DocumentID: &doc.ID}
	checkAbsent := func() {
		t.Helper()
		var n int
		if err := s.Read.QueryRowContext(ctx, "SELECT COUNT(*) FROM t_ai_file2documents").Scan(&n); err != nil || n != 0 {
			t.Fatalf("visible outside transaction: %d %v", n, err)
		}
	}
	rollback := errors.New("intentional rollback")
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		for _, parent := range []any{file, doc, &entity.Knowledgebase{ID: doc.KbID, TenantID: "owner", CreatedBy: "owner", Name: "Visible"}} {
			if err := tx.Create(parent).Error; err != nil {
				return err
			}
		}
		if err := links.CreateInTransaction(ctx, tx, mapping); err != nil {
			return err
		}
		if rows, err := links.GetKBInfoByFileID(ctx, tx, file.ID); err != nil || len(rows) != 1 || rows[0]["document_id"] != doc.ID || rows[0]["kb_id"] != doc.KbID {
			t.Fatalf("link details: %v %v", rows, err)
		}
		if err := links.DeleteByFileID(canceled, tx, file.ID); !errors.Is(err, context.Canceled) {
			t.Fatalf("canceled removal: %v", err)
		}
		if rows, err := links.GetByFileID(ctx, tx, file.ID); err != nil || len(rows) != 1 || rows[0].ID != mapping.ID {
			t.Fatalf("stored links: %v %v", rows, err)
		}
		checkAbsent()
		return rollback
	})
	if !errors.Is(err, rollback) {
		t.Fatal(err)
	}
	checkAbsent()
}
