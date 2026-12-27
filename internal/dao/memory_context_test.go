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

func TestMemoryTransactionContext(t *testing.T) {
	s := scratch.New(t)
	ctx := t.Context()
	if err := s.DB.AutoMigrate(&entity.Memory{}, &entity.User{}); err != nil {
		t.Fatal(err)
	}
	owner, id := s.Prefix+"owner", s.Prefix+"memory"
	m := dao.NewMemoryDAO()
	checkOutside := func() {
		t.Helper()
		var count int
		err := s.Read.QueryRowContext(ctx, "SELECT count(*) FROM t_ai_memories WHERE id=$1", id).Scan(&count)
		if err != nil || count != 0 {
			t.Fatalf("independent count %d, want zero: %v", count, err)
		}
	}
	rollback := errors.New("roll back test write")
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		if err := m.Create(ctx, tx, &entity.Memory{ID: id, Name: "one", TenantID: owner}); err != nil {
			return err
		}
		if err := m.UpdateByID(ctx, tx.Where("tenant_id=?", "other"), id, map[string]any{"name": "denied"}); err != nil {
			return err
		}
		row, err := m.GetByID(ctx, tx, id)
		if err != nil || row.Name != "one" {
			t.Fatalf("lost caller predicate or transaction: %v", err)
		}
		if err := m.UpdateByID(ctx, tx.Where("tenant_id=?", owner), id, map[string]any{"name": "two"}); err != nil {
			return err
		}
		scope := func(tenant string) *gorm.DB { return tx.Table("t_ai_memories AS m").Where("m.tenant_id=?", tenant) }
		if _, err := m.GetWithOwnerNameByID(ctx, scope("other"), id); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatalf("bypassed config projection: %v", err)
		}
		found, err := m.GetWithOwnerNameByID(ctx, scope(owner), id)
		if err != nil || found.ID != id || found.Name != "two" || found.OwnerName != nil {
			t.Fatalf("detail in transaction: %v", err)
		}
		byName, err := m.GetByNameAndTenant(ctx, tx, "two", owner)
		if err != nil || len(byName) != 1 || byName[0].ID != id {
			t.Fatalf("lookup by name: %v", err)
		}
		byOwner, err := m.GetByTenantID(ctx, tx, owner)
		if err != nil || len(byOwner) != 1 || byOwner[0].ID != id {
			t.Fatalf("lookup by owner: %v", err)
		}
		byID, err := m.GetByIDs(ctx, tx, []string{id, "not-found"})
		if err != nil || len(byID) != 1 || byID[0].Name != "two" {
			t.Fatalf("lookup by id list: %v", err)
		}
		list, total, err := m.GetByFilter(ctx, scope(owner), nil, nil, "", "", 1, 10)
		if err != nil || total != 1 || len(list) != 1 || list[0].ID != id {
			t.Fatalf("page in transaction: %v", err)
		}
		checkOutside()
		return rollback
	})
	if !errors.Is(err, rollback) {
		t.Fatal(err)
	}
	checkOutside()
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	if err := m.Create(canceled, s.DB, &entity.Memory{ID: id, Name: "one", TenantID: owner}); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled insert: %v", err)
	}
	if _, err := m.GetByID(canceled, s.DB, id); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled lookup: %v", err)
	}
	if _, err := dao.NewTenantModelDAO().ModelLabels(canceled, s.DB, owner, []string{id}); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled labels: %v", err)
	}
	checkOutside()
}
