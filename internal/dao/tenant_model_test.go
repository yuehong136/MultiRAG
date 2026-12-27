package dao

import (
	"testing"

	"gorm.io/gorm"
	"multirag/internal/entity"
)

func checkScopedModelMutations(t *testing.T, db *gorm.DB) {
	for _, model := range []entity.TenantModel{
		{ID: "first", ProviderID: "provider", InstanceID: "a", ModelName: "same", ModelType: int(entity.ModelTypeChat)},
		{ID: "second", ProviderID: "provider", InstanceID: "b", ModelName: "same", ModelType: int(entity.ModelTypeChat)},
	} {
		if err := db.Create(&model).Error; err != nil {
			t.Fatal(err)
		}
	}
	models := NewTenantModelDAO()
	for _, scope := range []struct{ provider, instance string }{{"foreign", "a"}, {"provider", "b"}} {
		rows, err := models.UpdateStatusByIDAndScope(t.Context(), db, "first", scope.provider, scope.instance, "inactive")
		if err != nil || rows != 0 {
			t.Fatalf("wrong-scope update affected %d: %v", rows, err)
		}
		rows, err = models.DeleteByModelIDAndProviderIDAndInstanceID(t.Context(), db, "first", scope.provider, scope.instance)
		if err != nil || rows != 0 {
			t.Fatalf("wrong-scope delete affected %d: %v", rows, err)
		}
	}
	rows, err := models.UpdateStatusByIDAndScope(t.Context(), db, "first", "provider", "a", "inactive")
	if err != nil || rows != 1 {
		t.Fatalf("update affected %d: %v", rows, err)
	}
	stored, err := models.GetByID(t.Context(), db, "first")
	if err != nil || stored.Status != "inactive" {
		t.Fatalf("updated row %#v: %v", stored, err)
	}
	rows, err = models.DeleteByModelIDAndProviderIDAndInstanceID(t.Context(), db, "first", "provider", "a")
	if err != nil || rows != 1 {
		t.Fatalf("delete affected %d: %v", rows, err)
	}
	var count int64
	if err := db.Model(&entity.TenantModel{}).Where("id = ?", "first").Count(&count).Error; err != nil || count != 0 {
		t.Fatalf("deleted row count %d: %v", count, err)
	}
	stored, err = models.GetByID(t.Context(), db, "second")
	if err != nil || stored.Status != "active" {
		t.Fatalf("sibling row %#v: %v", stored, err)
	}
}
