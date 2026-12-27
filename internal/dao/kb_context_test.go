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

func TestKnowledgebaseTransactionContext(t *testing.T) {
	s := scratch.New(t)
	ctx := t.Context()
	if err := s.DB.AutoMigrate(&entity.Knowledgebase{}, &entity.Tenant{}, &entity.UserTenant{}); err != nil {
		t.Fatal(err)
	}
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	kb := dao.NewKnowledgebaseDAO()
	active := "1"
	row := &entity.Knowledgebase{ID: "dataset", TenantID: "owner", Name: "Graph", CreatedBy: "owner", Status: &active, ChunkNum: 7, TokenNum: 20}
	if err := kb.Create(canceled, s.DB, row); !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled create: %v", err)
	}
	checkAbsent := func() {
		t.Helper()
		var n int
		if err := s.Read.QueryRowContext(ctx, "SELECT COUNT(*) FROM t_ai_knowledgebases").Scan(&n); err != nil || n != 0 {
			t.Fatalf("visible outside transaction: %d %v", n, err)
		}
	}
	rollback := errors.New("intentional rollback")
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		if err := tx.Create(&entity.Tenant{ID: "owner", Status: &active}).Error; err != nil {
			return err
		}
		if err := tx.Create(&entity.UserTenant{ID: "m", UserID: "owner", TenantID: "owner", Role: "owner", Status: &active}).Error; err != nil {
			return err
		}
		if err := kb.Create(ctx, tx, row); err != nil {
			return err
		}
		if !kb.Accessible(ctx, tx, row.ID, "owner") || kb.Accessible(ctx, tx, row.ID, "stranger") {
			t.Fatal("unexpected membership")
		}
		if err := kb.AtomicIncreaseDocNumByID(ctx, tx, row.ID); err != nil {
			return err
		}
		if err := kb.DecreaseDocumentNum(ctx, tx, row.ID, 1, 4, 11); err != nil {
			return err
		}
		got, err := kb.GetReadableByID(ctx, tx, row.ID, "owner")
		if err != nil || got.DocNum != 0 || got.ChunkNum != 3 || got.TokenNum != 9 {
			t.Fatalf("updated counters: %v %v", got, err)
		}
		if _, err := kb.GetReadableByID(canceled, tx, row.ID, "owner"); !errors.Is(err, context.Canceled) {
			t.Fatalf("canceled read: %v", err)
		}
		datasets, err := kb.ListMCPDatasets(ctx, tx, "owner", 1, 10)
		if err != nil || len(datasets) != 1 || datasets[0].ID != row.ID {
			t.Fatalf("MCP view: %v %v", datasets, err)
		}
		if err := kb.Delete(ctx, tx, row.ID); err != nil {
			return err
		}
		if _, err := kb.GetByID(ctx, tx, row.ID); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatalf("inactive dataset: %v", err)
		}
		checkAbsent()
		return rollback
	})
	if !errors.Is(err, rollback) {
		t.Fatal(err)
	}
	checkAbsent()
}
