package dao_test

import (
	"context"
	"errors"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

func TestIngestionTaskTransactionContext(t *testing.T) {
	s := scratch.New(t)
	ctx := t.Context()
	if err := s.DB.AutoMigrate(&entity.IngestionTask{}, &entity.IngestionTaskLog{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.Knowledgebase{}); err != nil {
		t.Fatal(err)
	}
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	tasks := dao.NewIngestionTaskDAO()
	logs := dao.NewIngestionTaskLogDAO()
	active := "1"
	row := &entity.IngestionTask{ID: "job", UserID: "owner", DocumentID: "doc", DatasetID: "dataset", Status: common.IngestionTaskCreated, AttemptID: "attempt"}
	checkAbsent := func() {
		t.Helper()
		var n int
		if err := s.Read.QueryRowContext(ctx, "SELECT COUNT(*) FROM ingestion_task").Scan(&n); err != nil || n != 0 {
			t.Fatalf("visible outside transaction: %d %v", n, err)
		}
	}
	rollback := errors.New("intentional rollback")
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		for _, parent := range []any{&entity.Tenant{ID: row.UserID, Status: &active}, &entity.UserTenant{ID: "member", UserID: row.UserID, TenantID: row.UserID, Status: &active, Role: "owner"}, &entity.Knowledgebase{ID: row.DatasetID, TenantID: row.UserID, CreatedBy: row.UserID, Name: "kb", Status: &active}} {
			if err := tx.Create(parent).Error; err != nil {
				return err
			}
		}
		if _, err := tasks.Create(ctx, tx, row); err != nil {
			return err
		}
		log := &entity.IngestionTaskLog{TaskID: row.ID, AttemptID: row.AttemptID, Checkpoint: entity.JSONMap{"step": "open"}}
		if err := logs.Create(ctx, tx, log); err != nil {
			return err
		}
		log.Checkpoint["step"] = "done"
		if err := logs.Update(ctx, tx, log); err != nil {
			return err
		}
		if got, err := logs.LatestLogByTaskID(ctx, tx, row.ID, row.AttemptID); err != nil || got.Checkpoint["step"] != "done" {
			t.Fatalf("checkpoint: %v %v", got, err)
		}
		if _, err := tasks.GetByID(canceled, tx, row.ID); !errors.Is(err, context.Canceled) {
			t.Fatalf("canceled task read: %v", err)
		}
		ids := []string{row.ID}
		if err := tasks.RemoveOwned(ctx, tx, "other", ids); !errors.Is(err, common.ErrTaskNotFound) {
			t.Fatalf("wrong owner: %v", err)
		}
		if err := tasks.RemoveOwned(ctx, tx, row.UserID, ids); err != nil {
			return err
		}
		if _, err := tasks.GetByID(ctx, tx, row.ID); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatalf("deleted task: %v", err)
		}
		checkAbsent()
		return rollback
	})
	if !errors.Is(err, rollback) {
		t.Fatal(err)
	}
	checkAbsent()
}
