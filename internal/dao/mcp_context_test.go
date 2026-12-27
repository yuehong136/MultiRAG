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

func TestMCPServerTransactionContext(t *testing.T) {
	s := scratch.New(t)
	ctx := t.Context()
	if err := s.DB.AutoMigrate(&entity.MCPServer{}); err != nil {
		t.Fatal(err)
	}
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	servers := dao.NewMCPServerDAO()
	row := &entity.MCPServer{ID: "endpoint", Name: "Tools", TenantID: "owner", URL: "https://example.invalid/mcp", ServerType: "sse"}
	checkAbsent := func() {
		t.Helper()
		var n int
		if err := s.Read.QueryRowContext(ctx, "SELECT COUNT(*) FROM t_ai_mcp_server").Scan(&n); err != nil || n != 0 {
			t.Fatalf("visible outside transaction: %d %v", n, err)
		}
	}
	rollback := errors.New("intentional rollback")
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		if err := tx.Create(row).Error; err != nil {
			return err
		}
		taken, err := servers.LockAndCheckName(ctx, tx, row.TenantID, row.Name, "")
		if err != nil || !taken {
			t.Fatalf("missing name conflict: %v %v", taken, err)
		}
		if taken, err := servers.NameTaken(ctx, tx, row.TenantID, row.Name, row.ID); err != nil || taken {
			t.Fatalf("self conflict: %v %v", taken, err)
		}
		if _, err := servers.GetByIDAndTenant(ctx, tx, row.ID, "other"); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatalf("cross-tenant lookup: %v", err)
		}
		if got, err := servers.GetByIDAndTenant(ctx, tx, row.ID, row.TenantID); err != nil || got.Name != row.Name {
			t.Fatalf("lookup: %v %v", got, err)
		}
		if _, err := servers.LockAndCheckName(canceled, tx, row.TenantID, row.Name, ""); !errors.Is(err, context.Canceled) {
			t.Fatalf("canceled lock: %v", err)
		}
		checkAbsent()
		return rollback
	})
	if !errors.Is(err, rollback) {
		t.Fatal(err)
	}
	checkAbsent()
}
