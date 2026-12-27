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

func TestSearchTransactionContext(t *testing.T) {
	s := scratch.New(t)
	ctx := t.Context()
	if err := s.DB.AutoMigrate(&entity.Search{}); err != nil {
		t.Fatal(err)
	}
	d := dao.NewSearchDAO()
	id, owner, active := s.Prefix+"search", s.Prefix+"owner", "1"
	check := func() {
		t.Helper()
		var count int
		if err := s.Read.QueryRowContext(ctx, "SELECT count(*) FROM t_ai_search WHERE id=$1", id).Scan(&count); err != nil || count != 0 {
			t.Fatalf("leaked search: %d %v", count, err)
		}
	}
	rollback := errors.New("rollback")
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		if err := d.Create(ctx, tx, &entity.Search{ID: id, TenantID: owner, CreatedBy: owner, Name: "private", SearchConfig: entity.JSONMap{}, Status: &active}); err != nil {
			return err
		}
		if err := d.UpdateByID(ctx, tx.Where("tenant_id=?", "other"), id, map[string]any{"name": "denied"}); err != nil {
			return err
		}
		row, err := d.GetByTenantIDAndID(ctx, tx, owner, id)
		if err != nil || row.Name != "private" {
			t.Fatalf("scoped search: %v %v", row, err)
		}
		for _, user := range []string{owner, "other"} {
			ok, err := d.Accessible4Deletion(ctx, tx, id, user)
			if err != nil || ok != (user == owner) {
				t.Fatalf("deletion for %q: %t %v", user, ok, err)
			}
		}
		check()
		return rollback
	})
	if !errors.Is(err, rollback) {
		t.Fatal(err)
	}
	check()
	dead, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := d.GetDetailByID(dead, s.DB, id); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancel detail: %v", err)
	}
	if _, _, err := d.ListByTenantIDs(dead, s.DB, nil, owner, 1, 10, "", false, ""); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancel list: %v", err)
	}
}
