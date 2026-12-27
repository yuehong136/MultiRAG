package dao

import (
	"errors"
	"testing"

	"multirag/internal/common"
	"multirag/internal/entity"

	"gorm.io/gorm"
)

func TestIngestionTaskDAOUpdateStatusIfCurrentSucceeds(t *testing.T) {
	db := setupTaskTestDB(t)
	orig := DB
	DB = db
	t.Cleanup(func() { DB = orig })

	task := &entity.IngestionTask{
		ID:         "task-1",
		UserID:     "user-1",
		DocumentID: "doc-1",
		DatasetID:  "kb-1",
		Status:     common.IngestionTaskCreated,
	}
	if err := db.Create(task).Error; err != nil {
		t.Fatalf("create task: %v", err)
	}

	updated, err := NewIngestionTaskDAO().UpdateStatusIfCurrent(t.Context(), db, "task-1", common.IngestionTaskCreated, common.IngestionTaskRunning)
	if err != nil {
		t.Fatalf("UpdateStatusIfCurrent failed: %v", err)
	}
	if !updated {
		t.Fatal("expected update to succeed")
	}

	reloaded, err := NewIngestionTaskDAO().GetByID(t.Context(), db, "task-1")
	if err != nil {
		t.Fatalf("reload task: %v", err)
	}
	if reloaded.Status != common.IngestionTaskRunning {
		t.Fatalf("status = %q, want %q", reloaded.Status, common.IngestionTaskRunning)
	}
}

func TestIngestionTaskDAOCreateRejectsExistingTerminalTask(t *testing.T) {
	db := setupTaskTestDB(t)
	orig := DB
	DB = db
	t.Cleanup(func() { DB = orig })

	testCases := []struct {
		name   string
		status string
	}{
		{name: "failed", status: common.IngestionTaskFailed},
		{name: "stopped", status: common.IngestionTaskStopped},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			if err := db.Where("id = ?", "task-1").Delete(&entity.IngestionTask{}).Error; err != nil {
				t.Fatalf("clear task: %v", err)
			}
			task := &entity.IngestionTask{ID: "task-1", UserID: "user-1", DocumentID: "doc-1", DatasetID: "kb-1", Status: tc.status}
			if err := db.Create(task).Error; err != nil {
				t.Fatalf("create task: %v", err)
			}
			_, err := NewIngestionTaskDAO().Create(t.Context(), db, &entity.IngestionTask{ID: "task-2", UserID: "user-1", DocumentID: "doc-1", DatasetID: "kb-1", Status: common.IngestionTaskCreated})
			if err == nil {
				t.Fatal("expected Create to reject duplicate document task")
			}
			reloaded, err := NewIngestionTaskDAO().GetByID(t.Context(), db, "task-1")
			if err != nil {
				t.Fatalf("reload task: %v", err)
			}
			if reloaded.Status != tc.status {
				t.Fatalf("status = %q, want %q", reloaded.Status, tc.status)
			}
		})
	}
}

func TestIngestionTaskDAODocumentIDIsUniqueAtDBLevel(t *testing.T) {
	db := setupTaskTestDB(t)
	orig := DB
	DB = db
	t.Cleanup(func() { DB = orig })

	first := &entity.IngestionTask{ID: "task-1", UserID: "user-1", DocumentID: "doc-1", DatasetID: "kb-1", Status: common.IngestionTaskCreated}
	if err := db.Create(first).Error; err != nil {
		t.Fatalf("create first task: %v", err)
	}

	second := &entity.IngestionTask{ID: "task-2", UserID: "user-1", DocumentID: "doc-1", DatasetID: "kb-1", Status: common.IngestionTaskCreated}
	err := db.Create(second).Error
	if !errors.Is(err, gorm.ErrDuplicatedKey) {
		t.Fatalf("expected duplicated key error, got %v", err)
	}
}

func TestIngestionTaskDAOUpdateStatusIfCurrentRejectsMismatchedStatus(t *testing.T) {
	db := setupTaskTestDB(t)
	orig := DB
	DB = db
	t.Cleanup(func() { DB = orig })

	task := &entity.IngestionTask{
		ID:         "task-1",
		UserID:     "user-1",
		DocumentID: "doc-1",
		DatasetID:  "kb-1",
		Status:     common.IngestionTaskStopping,
	}
	if err := db.Create(task).Error; err != nil {
		t.Fatalf("create task: %v", err)
	}

	updated, err := NewIngestionTaskDAO().UpdateStatusIfCurrent(t.Context(), db, "task-1", common.IngestionTaskCreated, common.IngestionTaskRunning)
	if err != nil {
		t.Fatalf("UpdateStatusIfCurrent failed: %v", err)
	}
	if updated {
		t.Fatal("expected update to be rejected")
	}

	reloaded, err := NewIngestionTaskDAO().GetByID(t.Context(), db, "task-1")
	if err != nil {
		t.Fatalf("reload task: %v", err)
	}
	if reloaded.Status != common.IngestionTaskStopping {
		t.Fatalf("status = %q, want %q", reloaded.Status, common.IngestionTaskStopping)
	}
}

func TestMigrateIngestionDocumentUniqueness(t *testing.T) {
	db := setupTaskTestDB(t)
	model := &entity.IngestionTask{}
	const name = "uidx_ingestion_task_document_id"
	if err := db.Migrator().DropIndex(model, name); err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{"a", "b"} {
		if err := db.Create(&entity.IngestionTask{ID: id, DocumentID: "doc"}).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := migrateIngestionTaskDocumentIDUnique(t.Context(), db); err == nil {
		t.Fatal("accepted duplicate document IDs")
	}
	var count int64
	if err := db.Model(model).Count(&count).Error; err != nil || count != 2 {
		t.Fatal("migration discarded tasks", count, err)
	}
	if err := db.Delete(model, "id=?", "b").Error; err != nil {
		t.Fatal(err)
	}
	for range 2 {
		if err := migrateIngestionTaskDocumentIDUnique(t.Context(), db); err != nil {
			t.Fatal(err)
		}
	}
	if err := db.Create(&entity.IngestionTask{ID: "c", DocumentID: "doc"}).Error; !errors.Is(err, gorm.ErrDuplicatedKey) {
		t.Fatal(err)
	}
}

func TestIngestionTaskDAORetirementIsScopedAndAtomic(t *testing.T) {
	db := setupTaskTestDB(t)
	raw, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { raw.Close() })
	ids := []string{common.IngestionTaskCreated, common.IngestionTaskStopped, common.IngestionTaskFailed, common.IngestionTaskCompleted}
	for _, id := range append(append([]string{}, ids...), common.IngestionTaskRunning, common.IngestionTaskStopping, "unknown") {
		if err := db.Create(&entity.IngestionTask{ID: id, UserID: "u", DocumentID: id, DatasetID: "kb", Status: id}).Error; err != nil {
			t.Fatal(err)
		}
	}
	check := func(want int64) {
		t.Helper()
		var n int64
		if err := db.Model(&entity.IngestionTask{}).Count(&n).Error; err != nil || n != want {
			t.Fatal(n, err)
		}
	}
	for _, other := range []string{common.IngestionTaskRunning, common.IngestionTaskStopping, "unknown"} {
		err := db.Transaction(func(tx *gorm.DB) error { return LockDocumentIngestions(tx, "kb", append(ids, other), true) })
		if !errors.Is(err, ErrDocumentIngestionActive) {
			t.Fatal(other, err)
		}
		check(7)
	}
	if err := db.Transaction(func(tx *gorm.DB) error { return LockDocumentIngestions(tx, "foreign", ids, true) }); err != nil {
		t.Fatal(err)
	}
	check(7)
	if err := db.Transaction(func(tx *gorm.DB) error { return LockDocumentIngestions(tx, "kb", ids, true) }); err != nil {
		t.Fatal(err)
	}
	check(3)
}
