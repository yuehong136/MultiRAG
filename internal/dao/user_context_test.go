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

func TestUserMembershipTransactionContext(t *testing.T) {
	s := scratch.New(t)
	if err := s.DB.AutoMigrate(&entity.User{}, &entity.UserTenant{}); err != nil {
		t.Fatal(err)
	}
	ctx, users, members := t.Context(), dao.NewUserDAO(), dao.NewUserTenantDAO()
	id, org, link := s.Prefix+"u", s.Prefix+"org", s.Prefix+"member"
	email := id + "@example.invalid"
	add := func(tx *gorm.DB) error {
		if err := users.Create(ctx, tx, &entity.User{ID: id, Email: email, Nickname: "Member"}); err != nil {
			return err
		}
		return members.Create(ctx, tx, &entity.UserTenant{ID: link, UserID: id, TenantID: org, Role: "normal", InvitedBy: org})
	}
	outside := func(want int) {
		t.Helper()
		var rows int
		err := s.Read.QueryRowContext(ctx, "SELECT (SELECT count(*) FROM t_ai_users WHERE id=$1) + (SELECT count(*) FROM t_ai_user_tenants WHERE user_id=$1 AND status='1')", id).Scan(&rows)
		if err != nil || rows != want {
			t.Fatalf("independent users and active memberships = %d, want %d: %v", rows, want, err)
		}
	}
	rollback := errors.New("roll back user and membership")
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		if err := add(tx); err != nil {
			return err
		}
		u, err := users.GetByEmail(ctx, tx, email)
		if err != nil || u.ID != id {
			t.Fatalf("read own user: %v", err)
		}
		if _, err := users.GetByUserID(ctx, tx.Where("id = ?", "other"), id); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatalf("user scope: %v", err)
		}
		if err := users.UpdateAccessToken(ctx, tx, u, "initial"); err != nil {
			return err
		}
		rotated, err := users.GetByAccessToken(ctx, tx, "initial")
		if err != nil || rotated.ID != u.ID {
			t.Fatalf("rotated session: %v", err)
		}
		if err := users.UpdateAccessToken(ctx, tx, u, "stale"); err != nil {
			return err
		}
		if _, err := users.GetByAccessToken(ctx, tx, "initial"); err != nil {
			return err
		}
		ids, err := members.GetTenantIDsByUserID(ctx, tx, id)
		if err != nil || len(ids) != 1 || ids[0] != org {
			t.Fatalf("tenant IDs = %v, %v", ids, err)
		}
		if rows, err := members.GetByUserIDAndRole(ctx, tx.Where("tenant_id = ?", "other"), id, "normal"); err != nil || len(rows) != 0 {
			t.Fatalf("member scope: %d rows, %v", len(rows), err)
		}
		if err := members.Delete(ctx, tx, link); err != nil {
			return err
		}
		if rows, err := members.GetByUserID(ctx, tx, id); err != nil || len(rows) != 0 {
			t.Fatalf("revoked: %d memberships, %v", len(rows), err)
		}
		outside(0)
		return rollback
	})
	if !errors.Is(err, rollback) {
		t.Fatal(err)
	}
	outside(0)
	if err := s.DB.Transaction(add); err != nil {
		t.Fatal(err)
	}
	outside(2)
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := users.GetByUserID(canceled, s.DB, id); !errors.Is(err, context.Canceled) {
		t.Fatalf("user lookup: %v", err)
	}
	if _, err := members.GetByUserID(canceled, s.DB, id); !errors.Is(err, context.Canceled) {
		t.Fatalf("membership lookup: %v", err)
	}
	if err := members.Delete(canceled, s.DB, link); !errors.Is(err, context.Canceled) {
		t.Fatalf("membership delete: %v", err)
	}
	if err := users.HardDelete(canceled, s.DB, id); !errors.Is(err, context.Canceled) {
		t.Fatalf("user delete: %v", err)
	}
	outside(2)
}
