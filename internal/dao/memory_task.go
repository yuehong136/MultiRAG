package dao

import (
	"context"
	"errors"
	"strconv"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"
	"multirag/internal/entity"
)

var ErrMemoryLeaseLost = errors.New("memory task claim is no longer current")

type MemoryTaskDAO struct{}

func NewMemoryTaskDAO() *MemoryTaskDAO { return &MemoryTaskDAO{} }

func dueMemoryTasks(db *gorm.DB, now time.Time) *gorm.DB {
	return db.Model(&entity.MemoryTask{}).Where("state IN ? AND retry_at<=? AND lease_until<=?", []string{entity.MemoryPending, entity.MemoryExtracted}, now.UnixMilli(), now.UnixMilli())
}

func (*MemoryTaskDAO) ListDue(ctx context.Context, db *gorm.DB, now time.Time, limit int) ([]string, error) {
	var ids []string
	if limit < 1 {
		return nil, nil
	}
	err := dueMemoryTasks(db.WithContext(ctx), now).Order("retry_at,task_id").Limit(limit).Pluck("task_id", &ids).Error
	return ids, err
}

func memoryProgress(db *gorm.DB, t *entity.MemoryTask) *gorm.DB {
	return db.Model(&entity.Task{}).Where("id=? AND task_type=? AND doc_id=? AND digest=? AND progress>=0 AND progress<1", t.TaskID, common.TaskTypeMemory, t.MemoryID, strconv.FormatInt(t.SourceID, 10))
}

func requireMemoryUpdate(res *gorm.DB) error {
	if res.Error != nil {
		return res.Error
	}
	if res.RowsAffected != 1 {
		return ErrMemoryLeaseLost
	}
	return nil
}

// Claim returns no task for a terminal or delayed delivery. An outstanding
// lease must not be acknowledged by a second worker.
func (*MemoryTaskDAO) Claim(ctx context.Context, db *gorm.DB, id, owner string, now time.Time, ttl time.Duration) (*entity.MemoryTask, error) {
	if id == "" || owner == "" || ttl <= 0 {
		return nil, ErrMemoryLeaseLost
	}
	var t entity.MemoryTask
	err := db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("task_id=?", id).Take(&t).Error
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil
		}
		if err != nil {
			return err
		}
		if t.State == entity.MemoryCompleted || t.State == entity.MemoryFailed || t.RetryAt > now.UnixMilli() {
			return nil
		}
		if t.LeaseUntil > now.UnixMilli() {
			return ErrMemoryLeaseLost
		}
		var projection entity.Task
		err = memoryProgress(tx, &t).Clauses(clause.Locking{Strength: "UPDATE"}).Take(&projection).Error
		if errors.Is(err, gorm.ErrRecordNotFound) {
			// Do not modify an unrelated, replaced or already terminal Task.
			return tx.Model(&t).Updates(map[string]any{"state": entity.MemoryFailed, "checkpoint": "", "owner": "", "lease_until": 0}).Error
		}
		if err != nil {
			return err
		}
		t.Attempts++
		t.LeaseUntil = now.Add(ttl).UnixMilli()
		t.Owner = owner
		if err := requireMemoryUpdate(dueMemoryTasks(tx, now).Where("task_id=?", id).Updates(map[string]any{"attempts": t.Attempts, "owner": owner, "lease_until": t.LeaseUntil})); err != nil {
			return err
		}
		progress := 0.15
		if t.State == entity.MemoryExtracted {
			progress = 0.6
		}
		return requireMemoryUpdate(memoryProgress(tx, &t).Updates(map[string]any{"progress": progress, "progress_msg": "Processing memory.", "retry_count": t.Attempts - 1}))
	})
	if err != nil || t.Owner != owner || t.LeaseUntil <= now.UnixMilli() {
		return nil, err
	}
	return &t, nil
}

func leasedMemoryTask(db *gorm.DB, t *entity.MemoryTask, now time.Time) *gorm.DB {
	return db.Model(&entity.MemoryTask{}).
		Where("task_id=? AND owner=? AND attempts=? AND lease_until>? AND state IN ?", t.TaskID, t.Owner, t.Attempts, now.UnixMilli(), []string{entity.MemoryPending, entity.MemoryExtracted}).
		Where("actor_id=? AND tenant_id=? AND memory_id=? AND source_id=? AND source_hash=?", t.ActorID, t.TenantID, t.MemoryID, t.SourceID, t.SourceHash)
}

func (*MemoryTaskDAO) RenewLease(ctx context.Context, db *gorm.DB, t *entity.MemoryTask, now time.Time, ttl time.Duration) error {
	scoped := db.WithContext(ctx)
	return requireMemoryUpdate(leasedMemoryTask(scoped, t, now).Where("EXISTS (?)", memoryProgress(scoped, t).Select("1")).Update("lease_until", now.Add(ttl).UnixMilli()))
}

// Advance commits the extraction checkpoint and its public progress together.
// A retry retains the allocated message IDs until the complete set is stored.
func (*MemoryTaskDAO) Advance(ctx context.Context, db *gorm.DB, t *entity.MemoryTask, now time.Time, state, checkpoint string, retryAt int64) error {
	progress := 0.15
	if state == entity.MemoryExtracted {
		progress = 0.6
	}
	message := "Extracted memory."
	updates := map[string]any{"state": state, "checkpoint": checkpoint, "retry_at": retryAt}
	switch {
	case retryAt > 0 && state == t.State:
		message = "Waiting to retry memory extraction."
	case state == entity.MemoryExtracted && t.State == entity.MemoryPending && checkpoint != "":
	case state == entity.MemoryCompleted && t.State == entity.MemoryExtracted:
		progress, message = 1, "Memory saved."
	case state == entity.MemoryFailed:
		progress, message = -1, "Memory extraction failed."
	default:
		return ErrMemoryLeaseLost
	}
	if retryAt > 0 || state != entity.MemoryExtracted {
		updates["owner"] = ""
		updates["lease_until"] = 0
	}
	if state == entity.MemoryCompleted || state == entity.MemoryFailed {
		updates["checkpoint"] = ""
	}
	return db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		if err := requireMemoryUpdate(leasedMemoryTask(tx, t, now).Where("state=?", t.State).Updates(updates)); err != nil {
			return err
		}
		var task entity.Task
		if err := memoryProgress(tx, t).Clauses(clause.Locking{Strength: "UPDATE"}).Take(&task).Error; err != nil {
			return err
		}
		projection := map[string]any{"progress": progress, "progress_msg": message}
		if task.BeginAt != nil {
			projection["process_duration"] = max(0, now.Sub(*task.BeginAt).Seconds())
		}
		return requireMemoryUpdate(memoryProgress(tx, t).Updates(projection))
	})
}
