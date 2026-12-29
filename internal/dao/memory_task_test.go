package dao_test

import (
	"errors"
	"sync"
	"testing"
	"time"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

func TestMemoryTaskLeaseScratch(t *testing.T) {
	f := scratch.New(t)
	db := f.DB
	ctx := t.Context()
	if err := db.AutoMigrate(&entity.Task{}, &entity.MemoryTask{}); err != nil {
		t.Fatal(err)
	}
	seed := func(id string, n int64, digest string) {
		t.Helper()
		if err := db.Create(&entity.Task{ID: id, DocID: "mem", TaskType: common.TaskTypeMemory, Digest: &digest}).Error; err != nil {
			t.Fatal(err)
		}
		if err := db.Create(&entity.MemoryTask{TaskID: id, MemoryID: "mem", TenantID: "t", ActorID: "a", SourceID: n, State: entity.MemoryPending}).Error; err != nil {
			t.Fatal(err)
		}
	}
	seed("job", 9007199254740993, "9007199254740993")
	q := dao.NewMemoryTaskDAO()
	read := func(state, checkpoint string, progress float64) {
		t.Helper()
		var s, c string
		var p float64
		if err := f.Read.QueryRow("SELECT state,checkpoint,progress FROM memory_tasks m JOIN t_ai_tasks t ON t.id=m.task_id WHERE t.id='job'").Scan(&s, &c, &p); err != nil || s != state || c != checkpoint || p != progress {
			t.Fatal("independent checkpoint", s, c, p, err)
		}
	}
	now := time.Now()
	const ttl = time.Minute
	read(entity.MemoryPending, "", 0)
	var wg sync.WaitGroup
	claims := make(chan *entity.MemoryTask, 2)
	for _, owner := range []string{"first", "second"} {
		wg.Go(func() {
			job, err := q.Claim(ctx, db, "job", owner, now, ttl)
			if err != nil && !errors.Is(err, dao.ErrMemoryLeaseLost) {
				t.Error(err)
			}
			if job != nil {
				claims <- job
			}
		})
	}
	wg.Wait()
	if len(claims) != 1 {
		t.Fatalf("owners %d", len(claims))
	}
	job := <-claims
	read(entity.MemoryPending, "", 0.15)
	tampered := *job
	tampered.SourceID++
	if err := q.RenewLease(ctx, db, &tampered, now, ttl); !errors.Is(err, dao.ErrMemoryLeaseLost) {
		t.Fatal("different message renewed the lease", err)
	}
	if err := db.Exec("UPDATE t_ai_tasks SET progress=1 WHERE id='job'").Error; err != nil {
		t.Fatal(err)
	}
	if err := q.RenewLease(ctx, db, job, now, ttl); !errors.Is(err, dao.ErrMemoryLeaseLost) {
		t.Fatal("terminal public task renewed the lease", err)
	}
	if err := db.Exec("UPDATE t_ai_tasks SET progress=0.15 WHERE id='job'").Error; err != nil {
		t.Fatal(err)
	}

	if err := q.RenewLease(ctx, db, job, now.Add(ttl/2), ttl); err != nil {
		t.Fatal(err)
	}
	if _, err := q.Claim(ctx, db, "job", "thief", now.Add(ttl), ttl); !errors.Is(err, dao.ErrMemoryLeaseLost) {
		t.Fatal("stole renewed lease", err)
	}
	now = now.Add(2 * ttl)
	next, err := q.Claim(ctx, db, "job", "third", now, ttl)
	if err != nil || next == nil {
		t.Fatal("reclaim", err)
	}
	if err := q.Advance(ctx, db, job, now, entity.MemoryFailed, "", 0); !errors.Is(err, dao.ErrMemoryLeaseLost) {
		t.Fatal("expired owner rewrote task", err)
	}
	if err := db.Exec("ALTER TABLE t_ai_tasks ADD CONSTRAINT progress_fault CHECK (progress<>0.6)").Error; err != nil {
		t.Fatal(err)
	}
	if err := q.Advance(ctx, db, next, now, entity.MemoryExtracted, "[]", 0); err == nil {
		t.Fatal("progress failed but checkpoint committed")
	}
	read(entity.MemoryPending, "", 0.15)
	if err := db.Exec("ALTER TABLE t_ai_tasks DROP CONSTRAINT progress_fault").Error; err != nil {
		t.Fatal(err)
	}
	if err := q.Advance(ctx, db, next, now, entity.MemoryExtracted, "[]", 0); err != nil {
		t.Fatal(err)
	}
	read(entity.MemoryExtracted, "[]", 0.6)
	next.State = entity.MemoryExtracted
	if err := q.Advance(ctx, db, next, now, next.State, "[]", now.Add(ttl).UnixMilli()); err != nil {
		t.Fatal(err)
	}
	ids, err := q.ListDue(ctx, db, now, 8)
	if err != nil || len(ids) != 0 {
		t.Fatal("retry before due", ids, err)
	}
	now = now.Add(ttl)
	ids, err = q.ListDue(ctx, db, now, 8)
	if err != nil || len(ids) != 1 || ids[0] != "job" {
		t.Fatal("lost retry", ids, err)
	}
	replay, err := q.Claim(ctx, db, "job", "last", now, ttl)
	if err != nil || replay == nil || replay.Checkpoint != "[]" {
		t.Fatal("checkpoint", err)
	}
	if err := q.Advance(ctx, db, replay, now, entity.MemoryCompleted, "", 0); err != nil {
		t.Fatal(err)
	}
	read(entity.MemoryCompleted, "", 1)
	seed("mismatch", 2, "3")
	for _, id := range []string{"mismatch", "job", "missing"} {
		if found, err := q.Claim(ctx, db, id, "new", now, ttl); err != nil || found != nil {
			t.Fatal("unbound claim", id, err)
		}
	}
	var state string
	var progress float64
	if err := f.Read.QueryRow("SELECT state,progress FROM memory_tasks m JOIN t_ai_tasks t ON t.id=m.task_id WHERE t.id='mismatch'").Scan(&state, &progress); err != nil || state != entity.MemoryFailed || progress != 0 {
		t.Fatal("unrelated task modified", err)
	}
	read(entity.MemoryCompleted, "", 1)
}
