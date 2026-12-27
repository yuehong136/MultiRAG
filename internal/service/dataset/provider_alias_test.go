package dataset

import (
	"testing"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	coresvc "multirag/internal/service"
)

func TestRegisteredProviderAliases(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.TenantModelProvider{}, &entity.TenantModelInstance{}); err != nil {
		t.Fatal(err)
	}
	if err := f.DB.Model(&entity.UserTenant{}).Where("id = ?", "owner").Update("role", "owner").Error; err != nil {
		t.Fatal(err)
	}
	catalog := &models.ProviderManager{Providers: []models.Provider{{Name: "SILICONFLOW"}}}
	svc := coresvc.NewModelProviderServiceWithCatalog(catalog, nil)
	if code, err := svc.AddModelProvider(t.Context(), " sIlIcOnFlOw ", "owner"); err != nil {
		t.Fatal(code, err)
	}
	var name string
	if err := f.Read.QueryRow("SELECT provider_name FROM tenant_model_provider WHERE tenant_id='owner'").Scan(&name); err != nil || name != "SILICONFLOW" {
		t.Fatal(name, err)
	}
	if code, err := svc.AddModelProvider(t.Context(), "SILICONFLOW", "owner"); code != common.CodeSuccess || err != nil {
		t.Fatal(code, err)
	}
	if rows, _, err := svc.ListProvidersOfTenant(t.Context(), "owner"); err != nil || len(rows) != 1 || rows[0]["name"] != name {
		t.Fatal(rows, err)
	}
	if code, err := svc.CreateProviderInstance(t.Context(), "SiliconFlow", "one", "fixture", "owner", ""); err != nil {
		t.Fatal(code, err)
	}
	for _, selector := range []string{"SiliconFlow", "SILICONFLOW", " siliconflow "} {
		rows, _, err := svc.ListProviderInstances(t.Context(), selector, "owner")
		if err != nil || len(rows) != 1 || rows[0]["instance_name"] != "one" {
			t.Fatal(rows, err)
		}
		if _, _, err := svc.ListProviderInstances(t.Context(), selector, "foreign"); err == nil {
			t.Fatal("unowned provider")
		}
	}
	for _, historic := range []string{"siliconflow", "SiliconFlow"} {
		if err := f.DB.Model(&entity.TenantModelProvider{}).Where("tenant_id = ?", "owner").Update("provider_name", historic).Error; err != nil {
			t.Fatal(err)
		}
		rows, _, err := svc.ListProvidersOfTenant(t.Context(), "owner")
		if err != nil || len(rows) != 1 || rows[0]["name"] != name || rows[0]["has_instance"] != true {
			t.Fatal("catalog label or instance state lost", rows, err)
		}
		if code, err := svc.AddModelProvider(t.Context(), name, "owner"); code != common.CodeSuccess || err != nil {
			t.Fatal(code, err)
		}
		var stored string
		if err := f.Read.QueryRow("SELECT provider_name FROM tenant_model_provider WHERE tenant_id='owner'").Scan(&stored); err != nil || stored != historic {
			t.Fatal("registration mutated a historical row", stored, err)
		}
	}
	if rows, _, err := svc.ListProviderInstances(t.Context(), name, "owner"); err != nil || len(rows) != 1 {
		t.Fatal(rows, err)
	}
	if code, err := svc.AddModelProvider(t.Context(), "SiliconFlow", "owner"); code != common.CodeSuccess || err != nil {
		t.Fatal(code, err)
	}
	if err := f.DB.Create(&entity.TenantModelProvider{ID: "separate", ProviderName: name, TenantID: "owner"}).Error; err != nil {
		t.Fatal(err)
	}
	rows, _, err := svc.ListProvidersOfTenant(t.Context(), "owner")
	if err != nil || len(rows) != 2 {
		t.Fatal("lost separate registrations", rows, err)
	}
	flags := map[any]any{}
	for _, row := range rows {
		flags[row["name"]] = row["has_instance"]
	}
	if flags["SiliconFlow"] != true || flags[name] != false {
		t.Fatal("ambiguous providers must retain their own state", flags)
	}
	if code, err := svc.AddModelProvider(t.Context(), "SiliconFlow", "owner"); code != common.CodeConflict || err == nil {
		t.Fatal("ambiguous registration accepted", code, err)
	}
	if rows, _, err := svc.ListProviderInstances(t.Context(), name, "owner"); err != nil || len(rows) != 0 {
		t.Fatal("exact identity lost", rows, err)
	}
	if _, err := svc.DeleteModelProvider(t.Context(), "owner", "siliconflow"); err == nil {
		t.Fatal("ambiguous deletion accepted")
	}
	if _, err := svc.DeleteModelProvider(t.Context(), "owner", name); err != nil {
		t.Fatal(err)
	}
	if rows, _, err := svc.ListProviderInstances(t.Context(), "SiliconFlow", "owner"); err != nil || len(rows) != 1 {
		t.Fatal(rows, err)
	}
}
