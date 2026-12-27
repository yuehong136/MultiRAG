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

func TestTaskTransactionContext(t *testing.T) {
	s := scratch.New(t)
	ctx := t.Context()
	if err := s.DB.AutoMigrate(&entity.Task{}); err != nil {
		t.Fatal(err)
	}
	d := dao.NewTaskDAO()
	doc := s.Prefix + "doc"
	check := func(want int) {
		t.Helper()
		var got int
		if err := s.Read.QueryRowContext(ctx, "SELECT count(*) FROM t_ai_tasks WHERE doc_id=$1", doc).Scan(&got); err != nil || got != want {
			t.Fatalf("independent task count %d, want %d: %v", got, want, err)
		}
	}
	if err := s.DB.Transaction(func(tx *gorm.DB) error {
		if err := d.Create(ctx, tx, &entity.Task{ID: "last", DocID: doc, FromPage: 3}); err != nil {
			return err
		}
		if err := d.CreateMany(ctx, tx, []*entity.Task{{ID: "first", DocID: doc}, {ID: "second", DocID: doc, FromPage: 2}, {ID: "other", DocID: "outside"}}); err != nil {
			return err
		}
		rows, err := d.GetByDocID(ctx, tx, doc)
		if err != nil || len(rows) != 3 || rows[0].ID != "first" || rows[1].ID != "second" || rows[2].ID != "last" {
			t.Fatalf("read own writes in page order: %v %v", rows, err)
		}
		all, err := d.GetAllTasks(ctx, tx.Where("doc_id=?", doc))
		if err != nil || len(all) != 3 {
			t.Fatalf("scoped tasks: %d %v", len(all), err)
		}
		check(0)
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	check(3)
	rollback := errors.New("rollback")
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		n, err := d.DeleteByDocIDs(ctx, tx.Where("from_page > 0"), []string{doc})
		if err != nil || n != 2 {
			t.Fatalf("scoped delete: %d %v", n, err)
		}
		if _, err = d.GetByID(ctx, tx, "last"); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatalf("in-transaction delete: %v", err)
		}
		check(3)
		return rollback
	})
	if !errors.Is(err, rollback) {
		t.Fatal(err)
	}
	dead, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := d.DeleteByDocIDs(dead, s.DB, []string{doc}); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancel delete: %v", err)
	}
	if err := d.CreateMany(dead, s.DB, []*entity.Task{{ID: "cancel", DocID: doc}}); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancel batch: %v", err)
	}
	check(3)
}
