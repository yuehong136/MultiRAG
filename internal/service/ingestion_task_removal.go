package service

import (
	"context"
	"errors"
	"strings"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
)

var ErrIngestionTaskUnavailable = errors.New("ingestion task unavailable")

func (s *DocumentService) RemoveIngestionTasks(ctx context.Context, userID string, ids []string) ([]map[string]string, error) {
	if strings.TrimSpace(userID) == "" || !common.ValidIngestionTaskIDs(ids) {
		return nil, ErrIngestionTaskUnavailable
	}
	if err := dao.NewIngestionTaskDAO().RemoveOwned(ctx, userID, ids); err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, ErrIngestionTaskUnavailable
		}
		return nil, err
	}
	rows := make([]map[string]string, len(ids))
	for i, id := range ids {
		rows[i] = map[string]string{"task_id": id, "remove": "success"}
	}
	return rows, nil
}

func (s *DocumentService) StopIngestionTasks(ctx context.Context, userID string, ids []string) ([]map[string]string, error) {
	if strings.TrimSpace(userID) == "" || !common.ValidIngestionTaskIDs(ids) {
		return nil, ErrIngestionTaskUnavailable
	}
	statuses, err := dao.NewIngestionTaskDAO().StopOwned(ctx, userID, ids)
	if err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, ErrIngestionTaskUnavailable
		}
		return nil, err
	}
	rows := make([]map[string]string, len(ids))
	for i, id := range ids {
		rows[i] = map[string]string{"id": id, "status": statuses[id]}
	}
	return rows, nil
}
