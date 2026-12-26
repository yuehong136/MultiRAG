package document

import (
	"errors"
	"testing"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/testsupport/ingestiondb"
)

func TestIngestionTaskServiceUnavailableVsConflict(t *testing.T) {
	db := ingestiondb.Open(t)
	ingestiondb.InsertTask(t, "other", "user-2", "d2", "kb-1")
	ingestiondb.InsertTask(t, "hidden", "user-1", "d3", "kb-2")
	ingestiondb.InsertTask(t, "own", "user-1", "d1", "kb-1")
	docs := NewDocumentService()
	for _, id := range []string{"missing", "other", "hidden"} {
		if _, err := docs.StopIngestionTasks(t.Context(), "user-1", []string{id}); !errors.Is(err, common.ErrTaskNotFound) {
			t.Fatal(id, err)
		}
		if _, err := docs.RemoveIngestionTasks(t.Context(), "user-1", []string{id}); !errors.Is(err, common.ErrTaskNotFound) {
			t.Fatal(id, err)
		}
	}
	for _, status := range []string{common.IngestionTaskRunning, common.IngestionTaskCompleted} {
		if err := db.Model(&entity.IngestionTask{}).Where("id=?", "own").Update("status", status).Error; err != nil {
			t.Fatal(err)
		}
		var err error
		if status == common.IngestionTaskRunning {
			_, err = docs.RemoveIngestionTasks(t.Context(), "user-1", []string{"own"})
		} else {
			_, err = docs.StopIngestionTasks(t.Context(), "user-1", []string{"own"})
		}
		if !errors.Is(err, common.ErrTaskStateConflict) {
			t.Fatal(status, err)
		}
	}
}
