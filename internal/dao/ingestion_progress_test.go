package dao

import (
	"testing"

	"multirag/internal/common"
	"multirag/internal/entity"
)

func TestIngestionProgressScopeAndRetry(t *testing.T) {
	db := setupTaskTestDB(t)
	if err := db.AutoMigrate(&entity.Document{}, &entity.IngestionTaskLog{}); err != nil {
		t.Fatal(err)
	}
	prev := DB
	DB = db
	t.Cleanup(func() { DB = prev })
	active := "1"
	for _, row := range []any{
		&entity.Document{ID: "doc", KbID: "kb", Run: &active, Status: &active, ParserConfig: entity.JSONMap{}},
		&entity.IngestionTask{ID: "task", DocumentID: "doc", DatasetID: "kb", Status: common.IngestionTaskRunning},
		&entity.IngestionTask{ID: "other", DocumentID: "doc-other", DatasetID: "other", Status: common.IngestionTaskRunning},
	} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	logs := NewIngestionTaskLogDAO()
	appendLog := func(name string, phase int) {
		if err := logs.Create(t.Context(), DB, &entity.IngestionTaskLog{TaskID: "task", Component: name, Phase: phase, Checkpoint: entity.JSONMap{}}); err != nil {
			t.Fatal(err)
		}
	}
	verify := func(taskID string, want float64) {
		if err := logs.MirrorProgress(t.Context(), DB, taskID, "doc", "", 2, "status"); err != nil {
			t.Fatal(err)
		}
		var doc entity.Document
		if err := db.First(&doc, "id=?", "doc").Error; err != nil || doc.Progress != want || *doc.Run != "1" {
			t.Fatalf("document progress=%v, want=%v, err=%v", doc.Progress, want, err)
		}
	}
	appendLog("one", 1)
	appendLog("", 0)
	appendLog("two", 2)
	aggregate, err := logs.AggregateProgress(t.Context(), DB, "task", "", 2)
	if err != nil || aggregate.Failed != 1 || aggregate.Done != 1 || aggregate.Running != 0 {
		t.Fatalf("aggregate=%+v error=%v", aggregate, err)
	}
	verify("task", .5)
	verify("other", .5)
	appendLog("two", 0)
	appendLog("two", 1)
	if err := db.Model(&entity.IngestionTask{}).Where("id=?", "task").Update("dataset_id", "other").Error; err != nil {
		t.Fatal(err)
	}
	verify("task", .5)
	if err := db.Model(&entity.IngestionTask{}).Where("id=?", "task").Update("dataset_id", "kb").Error; err != nil {
		t.Fatal(err)
	}
	verify("task", .99)
	if err := db.Model(&entity.IngestionTask{}).Where("id=?", "task").Update("status", common.IngestionTaskStopped).Error; err != nil {
		t.Fatal(err)
	}
	appendLog("two", 2)
	verify("task", .99)
	if err := db.Model(&entity.IngestionTask{}).Where("id=?", "task").Updates(map[string]any{"status": common.IngestionTaskRunning, "attempt_id": "retry"}).Error; err != nil {
		t.Fatal(err)
	}
	if err := logs.MirrorProgress(t.Context(), DB, "task", "doc", "retry", 2, "new"); err != nil {
		t.Fatal(err)
	}
	appendLog("two", 1)
	verify("task", 0)
	if err := logs.Create(t.Context(), DB, &entity.IngestionTaskLog{TaskID: "task", AttemptID: "retry", Component: "one", Phase: 1, Checkpoint: entity.JSONMap{}}); err != nil {
		t.Fatal(err)
	}
	if err := logs.MirrorProgress(t.Context(), DB, "task", "doc", "retry", 2, "new"); err != nil {
		t.Fatal(err)
	}
	verify("task", .5)

	// A user cancellation can commit before the task stop is acknowledged.
	// Late progress for the current attempt must leave that document untouched.
	if err := db.Model(&entity.Document{}).Where("id=?", "doc").Updates(map[string]any{"run": entity.TaskStatusCancel, "progress": -1, "progress_msg": "stopped"}).Error; err != nil {
		t.Fatal(err)
	}
	if err := logs.MirrorProgress(t.Context(), DB, "task", "doc", "retry", 2, "late"); err != nil {
		t.Fatal(err)
	}
	var canceled entity.Document
	if err := db.First(&canceled, "id=?", "doc").Error; err != nil || canceled.Run == nil || *canceled.Run != string(entity.TaskStatusCancel) || canceled.Progress != -1 || canceled.ProgressMsg == nil || *canceled.ProgressMsg != "stopped" {
		t.Fatal("late progress overwrote cancellation", err, canceled)
	}
}
