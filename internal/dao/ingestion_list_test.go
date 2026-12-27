package dao_test

import (
	"testing"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

func TestIngestionTaskListScope(t *testing.T) {
	services := scratch.New(t)
	old := dao.DB
	dao.DB = services.DB
	t.Cleanup(func() { dao.DB = old })
	if err := services.DB.AutoMigrate(&entity.IngestionTask{}); err != nil {
		t.Fatal(err)
	}
	for _, row := range []struct{ id, user, dataset string }{{"a", "first", "kb-1"}, {"b", "first", "kb-2"}, {"c", "other", "kb-1"}} {
		if err := services.DB.Create(&entity.IngestionTask{ID: row.id, UserID: row.user, DocumentID: "doc-" + row.id, DatasetID: row.dataset, Status: "CREATED"}).Error; err != nil {
			t.Fatal(err)
		}
	}
	repo := dao.NewIngestionTaskDAO()
	tasks, err := repo.ListByUserID(t.Context(), dao.DB, "first", 0, 0)
	if err != nil || len(tasks) != 2 || tasks[0].ID != "b" || tasks[1].ID != "a" {
		t.Fatalf("unexpected owned tasks: %v %v", tasks, err)
	}
	tasks, err = repo.ListByUserID(t.Context(), dao.DB, "first", 2, 1)
	if err != nil || len(tasks) != 1 || tasks[0].ID != "a" {
		t.Fatal("wrong page", err)
	}
	tasks, err = repo.ListByUserIDAndDatasetID(t.Context(), dao.DB, "first", "kb-1", 0, 0)
	if err != nil || len(tasks) != 1 || tasks[0].ID != "a" {
		t.Fatal("foreign task or missing task", err)
	}
	tasks, err = repo.ListByUserIDAndDatasetID(t.Context(), dao.DB, "other", "kb-2", 1, 1)
	if err != nil || len(tasks) != 0 {
		t.Fatal("foreign task visible", err)
	}
	var remaining int
	if err := services.Read.QueryRow("SELECT count(*) FROM ingestion_task WHERE status='CREATED'").Scan(&remaining); err != nil || remaining != 3 {
		t.Fatal("list mutated tasks", err)
	}
}

func TestIngestionTaskConcurrentClaimOrStop(t *testing.T) {
	services := scratch.New(t)
	if err := services.DB.AutoMigrate(&entity.IngestionTask{}); err != nil {
		t.Fatal(err)
	}
	task := &entity.IngestionTask{ID: "claim", UserID: "owner", DocumentID: "doc", DatasetID: "kb", Status: "CREATED"}
	if err := services.DB.Create(task).Error; err != nil {
		t.Fatal(err)
	}
	type result struct {
		status  string
		updated bool
		err     error
	}
	gate := make(chan struct{})
	out := make(chan result, 2)
	for _, status := range []string{"RUNNING", "STOPPED"} {
		go func() {
			<-gate
			updated, err := dao.NewIngestionTaskDAO().UpdateStatusIfCurrent(t.Context(), services.DB, task.ID, task.Status, status)
			out <- result{status, updated, err}
		}()
	}
	close(gate)
	first, second := <-out, <-out
	if first.err != nil || second.err != nil || first.updated == second.updated {
		t.Fatalf("expected one winner, got %+v %+v", first, second)
	}
	if !first.updated {
		first = second
	}
	var persisted string
	if err := services.Read.QueryRow("SELECT status FROM ingestion_task WHERE id='claim'").Scan(&persisted); err != nil || persisted != first.status {
		t.Fatal(persisted, first, err)
	}
}
