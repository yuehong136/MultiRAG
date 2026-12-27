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

func TestTenantTransactionContext(t *testing.T) {
	s := scratch.New(t)
	if err := s.DB.AutoMigrate(&entity.Tenant{}); err != nil {
		t.Fatal(err)
	}
	ctx, tenants, id := t.Context(), dao.NewTenantDAO(), s.Prefix+"org"
	state := func(want int) {
		t.Helper()
		var count int
		if err := s.Read.QueryRowContext(ctx, "SELECT count(*) FROM t_ai_tenants WHERE id=$1", id).Scan(&count); err != nil || count != want {
			t.Fatalf("tenant count = %d, want %d: %v", count, want, err)
		}
	}
	rollback := errors.New("rollback")
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		if err := tenants.Create(ctx, tx, &entity.Tenant{ID: id}); err != nil {
			return err
		}
		state(0)
		if _, err := tenants.GetByID(ctx, tx.Where("id = ?", "foreign"), id); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatalf("scope lost: %v", err)
		}
		if err := tenants.Update(ctx, tx, id, map[string]any{"name": "temporary"}); err != nil {
			return err
		}
		row, err := tenants.GetByID(ctx, tx, id)
		if err != nil || row.Name == nil || *row.Name != "temporary" {
			t.Fatalf("read own update: %v", err)
		}
		return rollback
	})
	if !errors.Is(err, rollback) {
		t.Fatal(err)
	}
	state(0)
	if err := tenants.Create(ctx, s.DB, &entity.Tenant{ID: id}); err != nil {
		t.Fatal(err)
	}
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	if err := tenants.Delete(canceled, s.DB, id); !errors.Is(err, context.Canceled) {
		t.Fatalf("delete: %v", err)
	}
	if _, err := tenants.GetByID(canceled, s.DB, id); !errors.Is(err, context.Canceled) {
		t.Fatalf("lookup: %v", err)
	}
	if _, err := tenants.GetByID(ctx, s.DB, id); err != nil {
		t.Fatal(err)
	}
	state(1)
	if err := tenants.HardDelete(ctx, s.DB, id); err != nil {
		t.Fatal(err)
	}
	state(0)
}
