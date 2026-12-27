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

func TestLicenseTransactionContext(t *testing.T) {
	s := scratch.New(t)
	ctx := t.Context()
	if err := s.DB.AutoMigrate(&entity.License{}); err != nil {
		t.Fatal(err)
	}
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	licenses := dao.NewLicenseDAO()
	if _, err := licenses.GetLatest(ctx, s.DB); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatalf("empty license store: %v", err)
	}
	if err := licenses.Create(canceled, s.DB, "canceled", "unused"); !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled write: %v", err)
	}
	checkAbsent := func() {
		t.Helper()
		var n int
		if err := s.Read.QueryRowContext(ctx, "SELECT COUNT(*) FROM t_ai_license").Scan(&n); err != nil || n != 0 {
			t.Fatalf("visible outside transaction: %d %v", n, err)
		}
	}
	rollback := errors.New("intentional rollback")
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		if err := licenses.Create(ctx, tx, "entry", "payload"); err != nil {
			return err
		}
		got, err := licenses.GetLatest(ctx, tx)
		if err != nil || got.ID != "entry" || got.License != "payload" {
			t.Fatalf("license: %v %v", got, err)
		}
		if _, err := licenses.GetLatest(canceled, tx); !errors.Is(err, context.Canceled) {
			t.Fatalf("canceled read: %v", err)
		}
		checkAbsent()
		return rollback
	})
	if !errors.Is(err, rollback) {
		t.Fatal(err)
	}
	checkAbsent()
}
