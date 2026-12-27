package service

import (
	"multirag/internal/testsupport/ingestiondb"

	"context"
	"errors"
	"testing"

	"multirag/internal/entity"
)

func TestIngestionChatRegistration(t *testing.T) {
	db := ingestiondb.Open(t)
	if err := db.AutoMigrate(&entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	simple, revision := "aabbccddaabbccddaabbccddaabbccdd", "11223344112233441122334411223344"
	for _, row := range []any{
		&entity.TenantModelProvider{ID: "p", TenantID: "tenant", ProviderName: "OpenAI"},
		&entity.TenantModelInstance{ID: "i", ProviderID: "p", InstanceName: "east", Status: "active"},
		&entity.TenantModel{ID: simple, ProviderID: "p", InstanceID: "i", ModelName: "simple", ModelType: int(entity.ModelTypeChat), Status: "active"},
		&entity.TenantModel{ID: revision, ProviderID: "p", InstanceID: "i", ModelName: "a@b", ModelType: int(entity.ModelTypeChat), Status: "active"},
	} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	for selector, want := range map[string]string{"simple@openai": simple, "simple@default@OpenAI": simple, "a@b@east@OpenAI": revision} {
		if got, err := ingestionChatRegistration(t.Context(), db, "tenant", selector); err != nil || got != want {
			t.Fatalf("%s: %s %v", selector, got, err)
		}
	}
	reject := func(owner, selector string) {
		t.Helper()
		if id, err := ingestionChatRegistration(t.Context(), db, owner, selector); err == nil || id != "" {
			t.Fatalf("unexpected binding for %s %s", owner, selector)
		}
	}
	reject("other", "simple@OpenAI")
	reject("tenant", "simple@missing@OpenAI")
	if err := db.Create(&entity.TenantModelInstance{ID: "j", ProviderID: "p", InstanceName: "west", Status: "active"}).Error; err != nil {
		t.Fatal(err)
	}
	reject("tenant", "simple@OpenAI")
	if err := db.Model(&entity.TenantModelInstance{}).Where("id=?", "j").Updates(map[string]any{"instance_name": "default", "status": "inactive"}).Error; err != nil {
		t.Fatal(err)
	}
	reject("tenant", "simple@OpenAI")
	if err := db.Model(&entity.TenantModel{}).Where("id=?", simple).Update("model_type", int(entity.ModelTypeEmbedding)).Error; err != nil {
		t.Fatal(err)
	}
	reject("tenant", "simple@east@OpenAI")
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := ingestionChatRegistration(ctx, db, "tenant", "simple@east@OpenAI"); !errors.Is(err, context.Canceled) {
		t.Fatal("cancellation lost", err)
	}
}
