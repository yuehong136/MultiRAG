package service

import (
	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"testing"
)

func TestRegisteredProviderAliases(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.TenantModelProvider{}, &entity.TenantModelInstance{}); err != nil {
		t.Fatal(err)
	}
	if err := f.DB.Model(&entity.UserTenant{}).Where("id = ?", "owner").Update("role", "owner").Error; err != nil {
		t.Fatal(err)
	}
	catalog := &models.ProviderManager{Providers: []models.Provider{{Name: "SiliconFlow"}}}
	svc := NewModelProviderServiceWithCatalog(catalog, nil)
	if code, err := svc.AddModelProvider(" sIlIcOnFlOw ", "owner"); err != nil {
		t.Fatal(code, err)
	}
	var name string
	if err := f.Read.QueryRow("SELECT provider_name FROM tenant_model_provider WHERE tenant_id='owner'").Scan(&name); err != nil || name != "SILICONFLOW" {
		t.Fatal(name, err)
	}
	if code, err := svc.AddModelProvider("SILICONFLOW", "owner"); code != common.CodeSuccess || err != nil {
		t.Fatal(code, err)
	}
	if rows, _, err := svc.ListProvidersOfTenant("owner"); err != nil || len(rows) != 1 || rows[0]["name"] != name {
		t.Fatal(rows, err)
	}
	if code, err := svc.CreateProviderInstance("SiliconFlow", "one", "fixture", "owner", ""); err != nil {
		t.Fatal(code, err)
	}
	for _, selector := range []string{"SiliconFlow", "SILICONFLOW", " siliconflow "} {
		rows, _, err := svc.ListProviderInstances(selector, "owner")
		if err != nil || len(rows) != 1 || rows[0]["instance_name"] != "one" {
			t.Fatal(rows, err)
		}
		if _, _, err := svc.ListProviderInstances(selector, "foreign"); err == nil {
			t.Fatal("unowned provider")
		}
	}
	if err := f.DB.Model(&entity.TenantModelProvider{}).Where("tenant_id = ?", "owner").Update("provider_name", "SiliconFlow").Error; err != nil {
		t.Fatal(err)
	}
	if rows, _, err := svc.ListProviderInstances(name, "owner"); err != nil || len(rows) != 1 {
		t.Fatal(rows, err)
	}
	if code, err := svc.AddModelProvider("SiliconFlow", "owner"); code != common.CodeSuccess || err != nil {
		t.Fatal(code, err)
	}
	if err := f.DB.Create(&entity.TenantModelProvider{ID: "separate", ProviderName: name, TenantID: "owner"}).Error; err != nil {
		t.Fatal(err)
	}
	if code, err := svc.AddModelProvider("SiliconFlow", "owner"); code != common.CodeConflict || err == nil {
		t.Fatal("ambiguous registration accepted", code, err)
	}
	if rows, _, err := svc.ListProviderInstances(name, "owner"); err != nil || len(rows) != 0 {
		t.Fatal("exact identity lost", rows, err)
	}
	if _, err := svc.DeleteModelProvider("owner", "siliconflow"); err == nil {
		t.Fatal("ambiguous deletion accepted")
	}
	if _, err := svc.DeleteModelProvider("owner", name); err != nil {
		t.Fatal(err)
	}
	if rows, _, err := svc.ListProviderInstances("SiliconFlow", "owner"); err != nil || len(rows) != 1 {
		t.Fatal(rows, err)
	}
}
