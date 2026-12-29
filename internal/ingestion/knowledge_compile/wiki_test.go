package knowledgecompile

import (
	"errors"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/entity"
)

func TestWikiTaskOwnershipAndLease(t *testing.T) {
	w, key, _ := fixture(t)
	ctx, db := t.Context(), w.db
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	must(db.AutoMigrate(&entity.Task{}))
	task := entity.Task{ID: "assigned", DocID: wikiTaskDocument, TaskType: "wiki"}
	other := entity.Task{ID: "unrelated", DocID: wikiTaskDocument, TaskType: "wiki"}
	must(db.Create(&task).Error)
	must(db.Create(&other).Error)
	kb := &entity.Knowledgebase{ID: key.DatasetID, TenantID: key.TenantID, WikiTaskID: &other.ID}
	must(db.Model(kb).Update("wiki_task_id", other.ID).Error)
	must(db.Create(&entity.KnowledgeCompileJob{
		TenantID: key.TenantID, DatasetID: key.DatasetID, Revision: 1,
		WikiTaskID: task.ID, WikiActor: key.TenantID, Published: "[]", Pending: "[]",
	}).Error)
	if _, err := TraceWiki(db, kb); !errors.Is(err, ErrPublicationChanged) {
		t.Fatal("trusted a foreign task pointer", err)
	}
	if err := CancelWiki(ctx, db, nil, kb, key.TenantID, other.ID, true); !errors.Is(err, ErrPublicationChanged) {
		t.Fatal("accepted a foreign task deletion", err)
	}
	var untouched entity.Task
	must(db.Where("id=?", other.ID).Take(&untouched).Error)
	if untouched.Progress != 0 {
		t.Fatal("touched foreign task")
	}
	must(db.Model(kb).Update("wiki_task_id", task.ID).Error)
	kb.WikiTaskID = &task.ID
	c, err := w.acquire(ctx, key)
	must(err)
	if c == nil {
		t.Fatal("missing first claim")
	}
	must(db.Transaction(func(tx *gorm.DB) error {
		event, err := Withdraw(tx, key.TenantID, key.DatasetID, []string{"first"})
		if err == nil && (event == nil || event.Seq != 2 || event.EventType != EventDeleted) {
			t.Fatal("Wiki-only deletion did not wake consumer")
		}
		return err
	}))
	must(c.failWiki(ctx, db))
	must(w.release(ctx, *c))
	got, err := TraceWiki(db, kb)
	must(err)
	if got == nil || got.ID != task.ID || got.Progress != 0 {
		t.Fatal("a stale failure overwrote the task", got)
	}
	requireJob(t, w, key, 2, 0)
	current, err := w.acquire(ctx, key)
	must(err)
	if current == nil {
		t.Fatal("missing second claim")
	}
	must(current.failWiki(ctx, db))
	must(w.release(ctx, *current))
	got, err = TraceWiki(db, kb)
	must(err)
	if got == nil || got.ID != task.ID || got.Progress != -1 {
		t.Fatal("current failure was not recorded", got)
	}
}
