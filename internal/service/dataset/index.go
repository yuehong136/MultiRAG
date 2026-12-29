//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package dataset

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strings"
	"time"

	"github.com/cespare/xxhash/v2"
	"github.com/google/uuid"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
	docsvc "multirag/internal/service/document"
	"multirag/internal/utility"
)

func (s *DatasetService) newRaptorOrGraphRagTask(ctx context.Context, tx *gorm.DB, sampleDoc *entity.Document, taskType string, taskDocID string, queueDocID string, docIDs []string) (*entity.Task, map[string]interface{}, error) {
	if len(docIDs) == 0 {
		docIDs = make([]string, 0)
	}
	if taskType != "graphrag" && taskType != "raptor" && taskType != "mindmap" {
		return nil, nil, errors.New("type should be graphrag, raptor or mindmap")
	}

	chunkingConfig, err := s.documentDAO.GetChunkingConfig(ctx, tx, sampleDoc.ID)
	if err != nil {
		return nil, nil, err
	}

	hasher := xxhash.New()
	keys := make([]string, 0, len(chunkingConfig))
	for key := range chunkingConfig {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	for _, key := range keys {
		_, _ = hasher.Write([]byte(key))
		_, _ = hasher.Write([]byte{0})
		v, mErr := json.Marshal(chunkingConfig[key])
		if mErr != nil {
			return nil, nil, mErr
		}
		_, _ = hasher.Write(v)
		_, _ = hasher.Write([]byte{0})
	}

	taskID := utility.GenerateUUID()
	beginAt := time.Now().Truncate(time.Second)
	progressMsg := beginAt.Format("15:04:05") + " created task " + taskType

	for _, field := range []interface{}{taskDocID, coresvc.MaximumTaskPageNumber, coresvc.MaximumTaskPageNumber, taskType} {
		_, _ = hasher.Write([]byte(fmt.Sprint(field)))
	}
	digest := fmt.Sprintf("%016x", hasher.Sum64())
	task := &entity.Task{
		ID:          taskID,
		DocID:       taskDocID,
		FromPage:    coresvc.MaximumTaskPageNumber,
		ToPage:      coresvc.MaximumTaskPageNumber,
		TaskType:    taskType,
		ProgressMsg: &progressMsg,
		BeginAt:     &beginAt,
		Digest:      &digest,
	}

	queueMessage := map[string]interface{}{
		"id":                taskID,
		"doc_id":            queueDocID,
		"from_page":         coresvc.MaximumTaskPageNumber,
		"to_page":           coresvc.MaximumTaskPageNumber,
		"task_type":         taskType,
		"progress_msg":      progressMsg,
		"begin_at":          beginAt.Format("2006-01-02 15:04:05"),
		"digest":            digest,
		"doc_ids":           docIDs,
		"dataset_commit_id": sampleDoc.KbID,
	}

	return task, queueMessage, nil
}

func datasetIndexTaskIDColumn(indexType string) string {
	switch indexType {
	case "graph":
		return "graphrag_task_id"
	case "raptor":
		return "raptor_task_id"
	case "mindmap":
		return "mindmap_task_id"
	default:
		return ""
	}
}

func datasetIndexTaskID(kb *entity.Knowledgebase, indexType string) string {
	if kb == nil {
		return ""
	}
	switch indexType {
	case "graph":
		if kb.GraphragTaskID != nil {
			return *kb.GraphragTaskID
		}
	case "raptor":
		if kb.RaptorTaskID != nil {
			return *kb.RaptorTaskID
		}
	case "mindmap":
		if kb.MindmapTaskID != nil {
			return *kb.MindmapTaskID
		}
	}
	return ""
}

const graphRaptorQueueDocID = "graph_raptor_x"

var indexTypeToTaskType = map[string]string{"graph": "graphrag", "raptor": "raptor", "mindmap": "mindmap"}

func (s *DatasetService) RunIndex(ctx context.Context, userID, datasetID, indexType string) (map[string]any, common.ErrorCode, error) {
	if indexType == "wiki" {
		return s.runWiki(ctx, userID, datasetID)
	}
	kind, ok := indexTypeToTaskType[indexType]
	if !ok {
		return nil, common.CodeDataError, fmt.Errorf("Invalid index type '%s'. Must be one of [graph raptor mindmap wiki]", indexType)
	}
	code := common.CodeServerError
	var taskID string
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		// Some older datasets contain a progress document for the virtual queue
		// ID. Lock it before the dataset, matching document parse/delete order.
		var marker entity.Document
		found := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Select("id").Where("id=? AND kb_id=?", graphRaptorQueueDocID, datasetID).Take(&marker).Error
		if found != nil && !errors.Is(found, gorm.ErrRecordNotFound) {
			return found
		}
		kb, err := docsvc.AuthorizeDocumentDelete(tx, datasetID, userID, true)
		if err != nil {
			return err
		}
		existing := datasetIndexTaskID(kb, indexType)
		if existing != "" {
			var old entity.Task
			err := tx.Where("id=?", existing).Take(&old).Error
			if err == nil && old.Progress != 1 && old.Progress != -1 {
				code = common.CodeDataError
				return fmt.Errorf("Task %s is already running", existing)
			}
			if err != nil && !errors.Is(err, gorm.ErrRecordNotFound) {
				return err
			}
		}
		redis := redisengine.Get()
		if redis == nil {
			return errors.New("Redis unavailable")
		}
		if indexType == "graph" {
			active, err := redis.GetClient().Exists(ctx, "graphrag:writer:"+kb.TenantID+":"+kb.ID).Result()
			if err != nil {
				return err
			}
			if active != 0 {
				code = common.CodeDataError
				return errors.New("GraphRAG writer is still active")
			}
		}
		docs, _, err := s.documentDAO.GetByKBID(ctx, tx, kb.ID)
		if err != nil {
			return err
		}
		if len(docs) == 0 {
			code = common.CodeDataError
			return fmt.Errorf("No documents in Dataset %s", kb.ID)
		}
		ids := make([]string, len(docs))
		for i, doc := range docs {
			ids[i] = doc.ID
		}
		task, payload, err := s.newRaptorOrGraphRagTask(ctx, tx, docs[0], kind, docs[0].ID, graphRaptorQueueDocID, ids)
		if err != nil {
			return err
		}
		if err = tx.Create(task).Error; err != nil {
			return err
		}
		if marker.ID != "" {
			if err := tx.Model(&entity.Document{}).Where("id=? AND kb_id=?", marker.ID, datasetID).Updates(map[string]any{"progress_msg": "Task is queued...", "process_begin_at": task.BeginAt}).Error; err != nil {
				return err
			}
		}
		if err = tx.Model(&entity.Knowledgebase{}).Where("id=?", kb.ID).Update(datasetIndexTaskIDColumn(indexType), task.ID).Error; err != nil {
			return err
		}
		// The Redis consumer waits on the dataset lock and checks the committed task.
		if err := redis.QueueDatasetTasks(ctx, []string{"te.0.common"}, []map[string]any{payload}); err != nil {
			return fmt.Errorf("Redis queue unavailable: %w", err)
		}
		taskID = task.ID
		return nil
	})
	if err != nil {
		if errors.Is(err, docsvc.ErrDocumentDeleteForbidden) {
			return nil, common.CodeDataError, coresvc.ErrDatasetAccessDenied
		}
		if code == common.CodeServerError {
			return nil, code, errors.New("Failed to submit dataset index task")
		}
		return nil, code, err
	}
	return map[string]any{"task_id": taskID}, common.CodeSuccess, nil
}

func (s *DatasetService) TraceIndex(ctx context.Context, datasetID, userID, indexType string) (*entity.Task, common.ErrorCode, error) {
	if indexType == "wiki" {
		return s.traceWiki(ctx, userID, datasetID)
	}
	if _, ok := indexTypeToTaskType[indexType]; !ok {
		return nil, common.CodeDataError, fmt.Errorf("Invalid index type '%s'. Must be one of [graph raptor mindmap wiki]", indexType)
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, dao.DB, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeDataError, coresvc.ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, common.CodeServerError, errors.New("database operation failed")
	}
	id := datasetIndexTaskID(kb, indexType)
	if id == "" {
		return nil, common.CodeSuccess, nil
	}
	var task entity.Task
	err = dao.DB.WithContext(ctx).Model(&entity.Task{}).
		Joins("JOIN t_ai_documents AS doc ON doc.id=t_ai_tasks.doc_id").
		Where("t_ai_tasks.id=? AND t_ai_tasks.task_type=? AND doc.kb_id=?", id, indexTypeToTaskType[indexType], datasetID).Take(&task).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeSuccess, nil
	}
	if err != nil {
		return nil, common.CodeServerError, errors.New("database operation failed")
	}
	return &task, common.CodeSuccess, nil
}

const (
	graphPhaseResolutionDone = "resolution_done"
	graphPhaseCommunityDone  = "community_done"
)

func datasetIndexTaskFinishAtColumn(indexType string) string {
	switch indexType {
	case "graph":
		return "graphrag_task_finish_at"
	case "raptor":
		return "raptor_task_finish_at"
	case "mindmap":
		return "mindmap_task_finish_at"
	}
	return ""
}

func clearGraphPhaseMarkers(ctx context.Context, redisClient *redisengine.Client, datasetID string) error {
	prefix := "graphrag:phase:" + datasetID + ":"
	return redisClient.GetClient().Del(ctx, prefix+graphPhaseResolutionDone, prefix+graphPhaseCommunityDone).Err()
}

// DeleteIndex invalidates the selected task and optionally removes its products.
// Keep the task and binding in SQL on external failure so cleanup is retryable.
func (s *DatasetService) DeleteIndex(ctx context.Context, userID, datasetID, indexType string, wipe bool, expectedTaskID string, store engine.DocEngine) (common.ErrorCode, error) {
	kind, ok := indexTypeToTaskType[indexType]
	if !ok && indexType != "wiki" {
		return common.CodeArgumentError, fmt.Errorf("Invalid index type '%s'", indexType)
	}
	if strings.TrimSpace(userID) == "" || datasetID == "" {
		return common.CodeDataError, errors.New("user_id and dataset_id are required")
	}
	if parsed, err := uuid.Parse(datasetID); err == nil {
		if parsed == uuid.Nil {
			return common.CodeDataError, errors.New("Invalid UUID format")
		}
		datasetID = strings.ReplaceAll(parsed.String(), "-", "")
	}
	if indexType == "wiki" {
		return s.deleteWiki(ctx, userID, datasetID, wipe, expectedTaskID, store)
	}
	authorized, err := s.kbDAO.GetReadableByID(ctx, dao.DB, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return common.CodeForbidden, coresvc.ErrDatasetAccessDenied
	}
	if err != nil {
		return common.CodeServerError, err
	}
	if wipe && indexType != "mindmap" && store == nil {
		return common.CodeServerError, errors.New("Document engine is not initialized")
	}
	code := common.CodeServerError
	err = dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) (result error) {
		var kb entity.Knowledgebase
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=? AND tenant_id=? AND status=?", datasetID, authorized.TenantID, "1").Take(&kb).Error; err != nil {
			return err
		}
		taskID := datasetIndexTaskID(&kb, indexType)
		if expectedTaskID != "" && expectedTaskID != taskID {
			code = common.CodeDataError
			return errors.New("Task binding changed; refresh the trace before deleting")
		}
		redisClient := redisengine.Get()
		if (taskID != "" || wipe && indexType == "graph") && redisClient == nil {
			return errors.New("Redis unavailable")
		}
		if taskID != "" {
			// A stale or corrupt pointer must never cancel a different dataset's task.
			var task entity.Task
			err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=?", taskID).Take(&task).Error
			if err != nil && !errors.Is(err, gorm.ErrRecordNotFound) {
				return err
			}
			if err == nil {
				var count int64
				if err := tx.Model(&entity.Document{}).Where("id=? AND kb_id=?", task.DocID, kb.ID).Count(&count).Error; err != nil {
					return err
				}
				if task.TaskType != kind || count != 1 {
					code = common.CodeDataError
					return errors.New("Index task does not belong to this dataset and type")
				}
				if err := redisClient.GetClient().Set(ctx, taskID+"-cancel", "x", time.Hour).Err(); err != nil {
					return err
				}
				if err := tx.Unscoped().Where("id=? AND doc_id=? AND task_type=?", taskID, task.DocID, kind).Delete(&entity.Task{}).Error; err != nil {
					return err
				}
			}
		}
		if wipe && indexType != "mindmap" {
			filter := map[string]any{"kb_id": kb.ID}
			var lease *docsvc.GraphDeleteLease
			if indexType == "graph" {
				cleaner := docsvc.NewDocumentDeleteService(tx, redisClient.GetClient(), store, nil)
				var err error
				lease, err = cleaner.ClaimGraphDeleteLease(ctx, kb.TenantID, kb.ID)
				if err != nil {
					return err
				}
				defer func() { result = errors.Join(result, lease.Release()) }()
				filter["knowledge_graph_kwd"] = []any{"graph", "subgraph", "entity", "relation", "community_report"}
			} else {
				filter["raptor_kwd"] = []any{"raptor"}
			}
			count, err := store.DeleteChunks(ctx, filter, "multirag_"+kb.TenantID, kb.ID)
			if err != nil {
				return err
			}
			if count < 0 {
				return errors.New("index deletion was not acknowledged")
			}
			if lease != nil {
				if err := lease.Check(ctx); err != nil {
					return err
				}
				if err := clearGraphPhaseMarkers(ctx, redisClient, kb.ID); err != nil {
					return err
				}
			}
		}
		return tx.Model(&kb).Updates(map[string]any{
			datasetIndexTaskIDColumn(indexType):       "",
			datasetIndexTaskFinishAtColumn(indexType): nil,
		}).Error
	})
	if err != nil {
		return code, err
	}
	return common.CodeSuccess, nil
}
