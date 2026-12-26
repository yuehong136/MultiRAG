package document

import (
	"context"
	"strings"

	"multirag/internal/common"
	coresvc "multirag/internal/service"
)

func (s *DocumentService) RemoveIngestionTasks(ctx context.Context, userID string, ids []string) ([]map[string]string, error) {
	if strings.TrimSpace(userID) == "" || !common.ValidIngestionTaskIDs(ids) {
		return nil, common.ErrTaskNotFound
	}
	return coresvc.NewIngestionTaskService().RemoveMany(ctx, ids, &userID)
}

func (s *DocumentService) StopIngestionTasks(ctx context.Context, userID string, ids []string) ([]map[string]string, error) {
	if strings.TrimSpace(userID) == "" || !common.ValidIngestionTaskIDs(ids) {
		return nil, common.ErrTaskNotFound
	}
	statuses, err := coresvc.NewIngestionTaskService().RequestStopMany(ctx, ids, &userID)
	if err != nil {
		return nil, err
	}
	rows := make([]map[string]string, len(ids))
	for i, id := range ids {
		rows[i] = map[string]string{"id": id, "status": statuses[i].Status}
	}
	return rows, nil
}
