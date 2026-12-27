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

func TestFileTransactionContext(t *testing.T) {
	s := scratch.New(t)
	ctx := t.Context()
	files := dao.NewFileDAO()
	if err := s.DB.AutoMigrate(&entity.File{}); err != nil {
		t.Fatal(err)
	}
	row := &entity.File{ID: "child", TenantID: "owner", ParentID: "shared", Name: "text", CreatedBy: "owner", Type: "doc"}
	committed := func(want int) {
		t.Helper()
		var n int
		if err := s.Read.QueryRowContext(ctx, "SELECT count(*) FROM t_ai_files WHERE parent_id=$1 AND tenant_id=$2", row.ParentID, row.TenantID).Scan(&n); err != nil || n != want {
			t.Fatalf("committed siblings: got %d, want %d: %v", n, want, err)
		}
	}
	abort := errors.New("roll back file changes")
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		if err := files.Create(ctx, tx, row); err != nil {
			return err
		}
		committed(0)
		got, err := files.Query(ctx, tx, row.Name, row.ParentID, row.TenantID)
		if err != nil || len(got) != 1 || got[0].ID != row.ID {
			t.Fatalf("read own file: %v %v", got, err)
		}
		other, err := files.Query(ctx, tx, row.Name, row.ParentID, "other")
		if err != nil || len(other) != 0 {
			t.Fatalf("other tenant: %v %v", other, err)
		}
		if err := files.UpdateByID(ctx, tx, row.ID, map[string]any{"name": "changed"}); err != nil {
			return err
		}
		updated, err := files.GetByID(ctx, tx, row.ID)
		if err != nil || updated.Name != "changed" {
			t.Fatalf("read own rename: %v %v", updated, err)
		}
		return abort
	})
	if !errors.Is(err, abort) {
		t.Fatal(err)
	}
	committed(0)
	if err := files.Insert(ctx, s.DB, row); err != nil {
		t.Fatal(err)
	}
	committed(1)
	cancelled, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := files.Query(cancelled, s.DB, row.Name, row.ParentID, row.TenantID); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled sibling lookup: %v", err)
	}
	if _, err := files.IsParentFolderExist(cancelled, s.DB, row.ParentID, row.TenantID); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled folder lookup: %v", err)
	}
	if _, err := files.DeleteByIDs(cancelled, s.DB, []string{row.ID}); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled delete: %v", err)
	}
	committed(1)
	if err := s.DB.Transaction(func(tx *gorm.DB) error { return files.Delete(ctx, tx, row.ID) }); err != nil {
		t.Fatal(err)
	}
	committed(0)
}
