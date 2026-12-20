// Package syncer hosts the read-only Go connector polling service.
// Python owns execution. Polling must never claim, acknowledge or complete work.
package syncer

import (
	"context"
	"errors"
	"time"

	"go.uber.org/zap"
	"gorm.io/gorm"
	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

type Syncer struct {
	id       string
	limit    int
	interval time.Duration
}

func NewSyncer(limit int, interval time.Duration) *Syncer {
	return &Syncer{id: utility.GenerateUUID(), limit: limit, interval: interval}
}

func (s *Syncer) Run(ctx context.Context, db *gorm.DB) error {
	return s.poll(ctx, func(ctx context.Context) error {
		var ids []string
		err := db.WithContext(ctx).Model(&entity.SyncLogs{}).Where("status = ?", string(entity.TaskStatusSchedule)).Limit(s.limit).Pluck("id", &ids).Error
		if err == nil {
			common.Debug("Scheduled connector tasks in poll window", zap.String("syncer_id", s.id), zap.Int("count", len(ids)))
		}
		return err
	})
}

func (s *Syncer) poll(ctx context.Context, check func(context.Context) error) error {
	if s.limit < 1 || s.interval <= 0 {
		return errors.New("positive file_syncer.max_concurrent_syncs and sync_interval required")
	}
	ticker := time.NewTicker(s.interval)
	defer ticker.Stop()
	for ctx.Err() == nil {
		if err := check(ctx); err != nil && ctx.Err() == nil {
			return err
		}
		select {
		case <-ctx.Done():
			return nil
		case <-ticker.C:
		}
	}
	return nil
}
