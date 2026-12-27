package dao

import (
	"errors"
	"testing"

	"gorm.io/gorm"
	"multirag/internal/entity"
)

func checkTenantStatus(t *testing.T, db *gorm.DB) {
	if err := db.AutoMigrate(&entity.Tenant{}); err != nil {
		t.Fatal(err)
	}
	tenants := NewTenantDAO()
	active := "1"
	row := entity.Tenant{ID: "tenant-status", Status: &active}
	if err := tenants.Create(t.Context(), db, &row); err != nil {
		t.Fatal(err)
	}
	if err := tenants.Delete(t.Context(), db, row.ID); err != nil {
		t.Fatal(err)
	}
	var status string
	if err := db.Raw("SELECT status FROM t_ai_tenants WHERE id = ?", row.ID).Scan(&status).Error; err != nil || status != "0" {
		t.Fatalf("soft-deleted status %q: %v", status, err)
	}
	if _, err := tenants.GetByID(t.Context(), db, row.ID); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatalf("soft-deleted tenant lookup: %v", err)
	}
	if err := tenants.Update(t.Context(), db, row.ID, map[string]any{"status": "1"}); err != nil {
		t.Fatal(err)
	}
	if restored, err := tenants.GetByID(t.Context(), db, row.ID); err != nil || restored.Status == nil || *restored.Status != "1" {
		t.Fatalf("restored tenant %#v: %v", restored, err)
	}
}
