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

func TestSkillSpaceTransactionContext(t *testing.T) {
	s := scratch.New(t)
	ctx := t.Context()
	if err := s.DB.AutoMigrate(&entity.SkillSpace{}, &entity.SkillSearchConfig{}); err != nil {
		t.Fatal(err)
	}
	spaces, configs := dao.NewSkillSpaceDAO(), dao.NewSkillSearchConfigDAO()
	id, owner, folder := s.Prefix+"space", s.Prefix+"owner", s.Prefix+"folder"
	check := func(want int) {
		t.Helper()
		var n, m int
		err := s.Read.QueryRowContext(ctx, "SELECT (SELECT count(*) FROM t_ai_go_skill_spaces WHERE id=$1 AND status='1'), (SELECT count(*) FROM t_ai_go_skill_search_configs WHERE space_id=$1)", id).Scan(&n, &m)
		if err != nil || n != want || m != want {
			t.Fatalf("independent state %d/%d, want %d: %v", n, m, want, err)
		}
	}
	if err := s.DB.Transaction(func(tx *gorm.DB) error {
		if err := spaces.Create(ctx, tx, &entity.SkillSpace{ID: id, TenantID: owner, FolderID: folder, Name: "library"}); err != nil {
			return err
		}
		cfg, err := configs.GetOrCreate(ctx, tx, owner, id, "embed")
		if err != nil {
			return err
		}
		again, err := configs.GetOrCreate(ctx, tx, owner, id, "embed")
		if err != nil || again.ID != cfg.ID {
			t.Fatalf("inconsistent config: %v %v", again, err)
		}
		if _, err := configs.GetByTenantID(ctx, tx, "other", id); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatalf("tenant isolation: %v", err)
		}
		space, err := spaces.GetByFolderID(ctx, tx, folder)
		if err != nil || space.ID != id {
			t.Fatalf("space in tx: %v %v", space, err)
		}
		check(0)
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	check(1)
	rollback := errors.New("rollback")
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		for _, want := range []bool{true, false} {
			ok, err := spaces.CASStatus(ctx, tx, id, entity.SpaceStatusActive, entity.SpaceStatusDeleting)
			if err != nil || ok != want {
				t.Fatalf("CAS want %t: %t %v", want, ok, err)
			}
		}
		if err := configs.DeleteAllByTenantSpace(ctx, tx, owner, id); err != nil {
			return err
		}
		if _, err := configs.GetByTenantID(ctx, tx, owner, id); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatalf("delete in tx: %v", err)
		}
		return rollback
	})
	if !errors.Is(err, rollback) {
		t.Fatal(err)
	}
	dead, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := spaces.CASStatus(dead, s.DB, id, entity.SpaceStatusActive, entity.SpaceStatusDeleting); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancel status: %v", err)
	}
	if err := configs.DeleteAllByTenantSpace(dead, s.DB, owner, id); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancel config deletion: %v", err)
	}
	check(1)
}
