package service

import (
	"context"
	"errors"
	"path/filepath"
	"strings"
	"testing"

	"gorm.io/gorm"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/testsupport/scratch"
)

func TestTenantModelResolutionUsesCallerTransaction(t *testing.T) {
	s := scratch.New(t)
	ctx := t.Context()
	if err := s.DB.AutoMigrate(&entity.Tenant{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}, &entity.TenantLLM{}); err != nil {
		t.Fatal(err)
	}
	manager, err := models.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	svc := NewModelProviderService()
	svc.providerManager = manager
	id := s.Prefix + "owner"
	modelID, vectorID := strings.Repeat("a", 32), strings.Repeat("b", 32)
	name := "private-chat"
	selector := name + "@selected@SiliconFlow"
	embedding := "Qwen/Qwen3-Embedding-0.6B"
	vector := embedding + "@selected@SiliconFlow"
	status := "1"
	before := dao.DB
	dao.DB = s.DB
	t.Cleanup(func() { dao.DB = before })
	readback := func() {
		t.Helper()
		var remaining int
		if err := s.Read.QueryRowContext(ctx, "SELECT (SELECT count(*) FROM t_ai_tenants)+(SELECT count(*) FROM tenant_model)+(SELECT count(*) FROM tenant_model_provider)+(SELECT count(*) FROM tenant_model_instance)").Scan(&remaining); err != nil || remaining != 0 {
			t.Fatalf("uncommitted rows: %d, %v", remaining, err)
		}
	}
	rollback := errors.New("rollback")
	err = s.DB.Transaction(func(tx *gorm.DB) error {
		if err := dao.NewTenantDAO().Create(ctx, tx, &entity.Tenant{ID: id, Status: &status, LLMID: selector, TenantLLMID: &modelID, EmbdID: vector, TenantEmbdID: &vectorID}); err != nil {
			return err
		}
		if err := dao.NewTenantModelProviderDAO().Create(ctx, tx, &entity.TenantModelProvider{ID: "provider", TenantID: id, ProviderName: "SiliconFlow"}); err != nil {
			return err
		}
		if err := dao.NewTenantModelInstanceDAO().Create(ctx, tx, &entity.TenantModelInstance{ID: "instance", ProviderID: "provider", InstanceName: "selected", APIKey: "fixture-key", Extra: `{"region":"default"}`, Status: "active"}); err != nil {
			return err
		}
		for _, row := range []entity.TenantModel{
			{ID: modelID, ProviderID: "provider", InstanceID: "instance", ModelName: name, ModelType: int(entity.ModelTypeChat), Extra: `{"max_tokens":2048,"model_types":["chat"]}`, Status: "active"},
			{ID: vectorID, ProviderID: "provider", InstanceID: "instance", ModelName: embedding, ModelType: int(entity.ModelTypeEmbedding), Status: "active"},
		} {
			if err := dao.NewTenantModelDAO().Create(ctx, tx, &row); err != nil {
				return err
			}
		}
		readback()
		if _, err := svc.GetChatModel(ctx, id, selector); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatal("another connection read a pending tenant", err)
		}
		if _, err := svc.getChatModel(ctx, tx, id, selector); err != nil {
			return err
		}
		if _, err := svc.getChatModelByID(ctx, tx, id, modelID); err != nil {
			return err
		}
		if _, err := svc.getEmbeddingModel(ctx, tx, id, vector); err != nil {
			return err
		}
		if _, err := svc.getEmbeddingModelByID(ctx, tx, id, vectorID); err != nil {
			return err
		}
		for _, ref := range []string{"", selector} {
			_, resolved, config, err := svc.getModelConfig(ctx, tx, id, ref, entity.ModelTypeChat)
			if err != nil || resolved != name || config.RegisteredModelID != modelID || config.InstanceID != "instance" || config.TenantID != id {
				t.Fatalf("resolution for %q: %s %v", ref, resolved, err)
			}
		}
		if err := dao.NewTenantDAO().Create(ctx, tx, &entity.Tenant{ID: "other", Status: &status}); err != nil {
			return err
		}
		if _, err := svc.getChatModelByID(ctx, tx, "other", modelID); err == nil {
			t.Fatal("cross-tenant binding")
		}
		canceled, cancel := context.WithCancel(ctx)
		cancel()
		if _, err := svc.getEmbeddingModelByID(canceled, tx, id, vectorID); !errors.Is(err, context.Canceled) {
			t.Fatalf("canceled: %v", err)
		}
		if err := tx.Model(&entity.TenantModel{}).Where("id=?", modelID).Update("status", "inactive").Error; err != nil {
			return err
		}
		if _, err := svc.getChatModel(ctx, tx, id, selector); !errors.Is(err, errModelDisabled) {
			t.Fatalf("disabled registration: %v", err)
		}
		return rollback
	})
	if !errors.Is(err, rollback) {
		t.Fatal(err)
	}
	readback()
}
