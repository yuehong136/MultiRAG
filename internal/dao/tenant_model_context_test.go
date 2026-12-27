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

func TestTenantModelTransactionContext(t *testing.T) {
	s := scratch.New(t)
	ctx := t.Context()
	if err := s.DB.AutoMigrate(&entity.TenantLLM{}, &entity.TenantModelGroup{}, &entity.TenantModelGroupMapping{}, &entity.LLMFactories{}); err != nil {
		t.Fatal(err)
	}
	llms := dao.NewTenantLLMDAO()
	groups, mappings := dao.NewTenantModelGroupDAO(), dao.NewTenantModelGroupMappingDAO()
	groupID, name, kind := s.Prefix+"group", "reader", "chat"
	link := &entity.TenantModelGroupMapping{GroupID: groupID, ProviderID: "p", InstanceID: "i", ModelID: "m"}
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	rollback := errors.New("rollback")
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		if err := tx.Create(&entity.TenantModelGroup{ID: groupID, GroupType: kind}).Error; err != nil {
			return err
		}
		if err := tx.Create(link).Error; err != nil {
			return err
		}
		if _, err := groups.GetByID(ctx, tx, groupID); err != nil {
			return err
		}
		if _, err := mappings.GetByID(ctx, tx, groupID, "p", "i", "m"); err != nil {
			return err
		}
		if _, err := mappings.GetByID(ctx, tx, groupID, "p", "other", "m"); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatal("foreign instance match", err)
		}
		row := &entity.TenantLLM{TenantID: s.Prefix, LLMFactory: "OpenAI", LLMName: &name, ModelType: &kind, Status: "1"}
		if err := llms.Create(ctx, tx, row); err != nil {
			return err
		}
		if got, resolved, err := dao.LookupTenantLLMByID(ctx, tx, llms, row.ID); err != nil || got.TenantID != s.Prefix || resolved != "reader@OpenAI" {
			t.Fatalf("by id: %s %v", resolved, err)
		}
		if _, resolved, err := dao.LookupTenantLLMByName(ctx, tx, llms, s.Prefix, name, entity.ModelTypeChat); err != nil || resolved != "reader@OpenAI" {
			t.Fatalf("by name: %s %v", resolved, err)
		}
		if _, _, err := dao.LookupTenantLLMByFactory(ctx, tx, llms, "other", "OpenAI", name, entity.ModelTypeChat); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatal("tenant mismatch", err)
		}
		if _, _, err := dao.LookupTenantLLMByName(canceled, tx, llms, s.Prefix, "reader@OpenAI", entity.ModelTypeChat); !errors.Is(err, context.Canceled) {
			t.Fatalf("factory lookup: %v", err)
		}
		if _, err := llms.DeleteByTenantID(canceled, tx, s.Prefix); !errors.Is(err, context.Canceled) {
			t.Fatalf("delete: %v", err)
		}
		return rollback
	})
	if !errors.Is(err, rollback) {
		t.Fatal(err)
	}
	var remaining int
	if err := s.Read.QueryRowContext(ctx, "SELECT (SELECT count(*) FROM tenant_model_group)+(SELECT count(*) FROM tenant_model_group_mapping)+(SELECT count(*) FROM t_ai_tenant_llms)").Scan(&remaining); err != nil || remaining != 0 {
		t.Fatalf("rollback: %d %v", remaining, err)
	}
}

func TestTimeRecordTransactionContext(t *testing.T) {
	s := scratch.New(t)
	if err := s.DB.AutoMigrate(&entity.TimeRecord{}); err != nil {
		t.Fatal(err)
	}
	records, ctx := dao.NewTimeRecordDAO(), t.Context()
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		for _, id := range []int64{1, 4, 9, 20} {
			if err := records.Create(ctx, tx, &entity.TimeRecord{ID: id, Data: "tick"}); err != nil {
				return err
			}
		}
		if err := records.DeleteOldest(ctx, tx, 1); err != nil {
			return err
		}
		if _, err := records.GetByID(ctx, tx, 1); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatal("oldest still present", err)
		}
		if n, err := records.GetCount(ctx, tx); err != nil || n != 3 {
			t.Fatalf("count: %d %v", n, err)
		}
		return records.KeepLatest(ctx, tx, 2)
	})
	if err != nil {
		t.Fatal(err)
	}
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	if err := records.DeleteAll(canceled, s.DB); !errors.Is(err, context.Canceled) {
		t.Fatalf("clear: %v", err)
	}
	recent, err := records.GetRecent(ctx, s.DB, 2)
	if err != nil || len(recent) != 2 || recent[0].ID != 20 || recent[1].ID != 9 {
		t.Fatal("wrong retention across sequence gaps", err)
	}
	var total int
	if err := s.Read.QueryRowContext(ctx, "SELECT count(*) FROM t_ai_time_records").Scan(&total); err != nil || total != 2 {
		t.Fatalf("persisted count: %d %v", total, err)
	}
}
