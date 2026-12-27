package service

import (
	"context"
	"errors"
	"testing"

	"gorm.io/gorm"
	"multirag/internal/agent/component"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

func TestAgentMemoryOriginTransaction(t *testing.T) {
	s := scratch.New(t)
	previous := dao.DB
	dao.DB = s.DB
	t.Cleanup(func() { dao.DB = previous })
	if err := s.DB.AutoMigrate(&entity.User{}, &entity.UserTenant{}, &entity.Tenant{}, &entity.Memory{}); err != nil {
		t.Fatal(err)
	}
	ctx := t.Context()
	owner, actor, bank, link := s.Prefix+"owner", s.Prefix+"member", s.Prefix+"memory", s.Prefix+"link"
	for _, row := range []any{
		&entity.User{ID: actor, Nickname: "Member", Email: actor + "@example.invalid"},
		&entity.Tenant{ID: owner},
		&entity.Memory{ID: bank, Name: bank, TenantID: owner, Permissions: "team"},
	} {
		if err := s.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	checkDenied := func(db *gorm.DB) {
		t.Helper()
		if _, err := accessibleMemoryForUpdate(db, actor, bank); !errors.Is(err, ErrMemoryAccessDenied) {
			t.Fatalf("unexpected access: %v", err)
		}
	}
	checkDenied(s.DB)
	rollback := errors.New("rollback membership")
	err := s.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		members := dao.NewUserTenantDAO()
		if err := members.Create(ctx, tx, &entity.UserTenant{ID: link, UserID: actor, TenantID: owner, Role: "normal", InvitedBy: owner}); err != nil {
			return err
		}
		allowed, err := accessibleMemoryForUpdate(tx, actor, bank)
		if err != nil || allowed.ID != bank {
			t.Fatalf("access inside transaction: %v", err)
		}
		checkDenied(s.DB)
		if err := members.Delete(ctx, tx, link); err != nil {
			return err
		}
		checkDenied(tx)
		return rollback
	})
	if !errors.Is(err, rollback) {
		t.Fatal(err)
	}
	checkDenied(s.DB)
	saver := agentMemorySaver{actorID: actor, canvasID: "canvas", sessionID: "active"}
	req := component.MemorySaveRequest{MemoryIDs: []string{bank}, UserID: owner, AgentID: "other", SessionID: "forged", UserInput: "question", AgentResponse: "answer"}
	if err := saver.Save(ctx, req); err == nil || err.Error() != "memory write declined" {
		t.Fatalf("foreign owner should be denied before queueing: %v", err)
	}
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := accessibleMemoryForUpdate(s.DB.WithContext(canceled), actor, bank); !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled access: %v", err)
	}
	if _, err := NewTenantService().GetTenantList(canceled, actor); !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled tenant listing: %v", err)
	}
}
