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

package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"
	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

type memoryQueue struct {
	publisher TaskPublisher
	client    *redis.Client
	prefix    string
}

// NewMemoryServiceWithQueue is used by deployments with a dedicated stream namespace.
func NewMemoryServiceWithQueue(store types.MemoryMessageStore, client *redis.Client, prefix string) *MemoryService {
	service := NewMemoryService(store)
	service.queue = memoryQueue{client: client, prefix: prefix}
	return service
}

// WithTaskPublisher routes only durable Go task IDs to the configured ingestor.
func (s *MemoryService) WithTaskPublisher(publisher TaskPublisher) *MemoryService {
	copy := *s
	copy.queue.publisher = publisher
	return &copy
}

type memoryAppender interface {
	InsertMemoryMessage(context.Context, string, string, map[string]any) ([]string, error)
}

type MemoryMessage struct {
	UserID        string
	AgentID       string
	SessionID     string
	UserInput     string
	AgentResponse string
}

type MemoryFailure struct {
	MemoryID string
	FailMsg  string
}

type QueueSaveResult struct {
	NotFound []string
	Failed   []MemoryFailure
}

type MemoryMessageService struct {
	publisher TaskPublisher
	tasks     *dao.MemoryTaskDAO
	memories  *MemoryService
	taskDAO   *dao.TaskDAO
}

func NewMemoryMessageService(memories *MemoryService) *MemoryMessageService {
	var publisher TaskPublisher
	if memories != nil {
		publisher = memories.queue.publisher
	}
	if publisher == nil && engine.GetMessageQueueEngine() != nil {
		publisher = NewMessageQueueTaskPublisher()
	}
	return &MemoryMessageService{
		publisher: publisher,
		tasks:     dao.NewMemoryTaskDAO(),
		memories:  memories,
		taskDAO:   dao.NewTaskDAO(),
	}
}

// QueueSaveToMemoryTask keeps the authenticated actor distinct from the external
// message subject. Each write rechecks access under the memory and tenant locks.
func (s *MemoryMessageService) QueueSaveToMemoryTask(ctx context.Context, memoryIDs []string, msg MemoryMessage, actorID string) (*QueueSaveResult, error) {
	res := &QueueSaveResult{}
	if len(memoryIDs) == 0 {
		return res, nil
	}
	if strings.TrimSpace(msg.AgentID) == "" {
		return nil, errors.New("memory: message.AgentID is required")
	}
	if s == nil || s.memories == nil {
		return nil, errors.New("memory: nil MemoryMessageService or memory dependency")
	}
	if strings.TrimSpace(actorID) == "" {
		return nil, ErrMemoryUnavailable
	}
	if _, ok := s.memories.docEngine.(memoryAppender); !ok {
		return nil, types.ErrMemoryWriteUnavailable
	}
	queue := s.counter()
	if queue.client == nil {
		return nil, errors.New("memory queue unavailable")
	}
	if s.publisher == nil {
		kind, err := queue.client.Type(ctx, queue.prefix+memoryTaskQueueName(0)).Result()
		if err != nil || kind != "none" && kind != "stream" {
			return nil, errors.New("memory queue unavailable")
		}
	}
	for _, memoryID := range memoryIDs {
		err := s.memories.withMemoryWrite(ctx, actorID, memoryID, 0, func(ctx context.Context, memory *entity.Memory) error {
			rawID, err := generateRawMessageID(ctx, queue)
			if err != nil {
				return err
			}
			mem := &CreateMemoryResponse{Memory: *memory}
			raw := buildRawMessage(rawID, memoryID, msg)
			task := buildTaskRow(rawID, memoryID)
			var durable *entity.MemoryTask
			if s.publisher != nil {
				durable = &entity.MemoryTask{TaskID: task["id"].(string), ActorID: actorID, TenantID: memory.TenantID, MemoryID: memoryID, SourceID: rawID, SourceHash: memorySourceHash(raw, memory, actorID), State: entity.MemoryPending}
			}
			if err = s.embedAndSave(ctx, mem, raw, task, durable); err != nil {
				return err
			}
			// Queue only after the worker can independently read both committed
			// SQL and the indexed source. Never report an ambiguous publish as success.
			if durable != nil {
				// A failed wake-up remains recoverable through the durable due scan.
				// Never duplicate this delivery on the Python stream.
				return s.wakeMemoryTask(durable.TaskID)
			}
			return queueMemoryTask(ctx, queue, memoryID, memory.TenantID, rawID, task, msg)
		})
		if err != nil {
			if errors.Is(err, ErrMemoryUnavailable) {
				res.NotFound = append(res.NotFound, memoryID)
			} else {
				res.Failed = append(res.Failed, MemoryFailure{MemoryID: memoryID, FailMsg: "Storage or queue confirmation failed."})
			}
		}
	}
	return res, nil
}

func (s *MemoryMessageService) counter() memoryQueue {
	q := s.memories.queue
	if q.client == nil {
		if client := redisengine.Get(); client != nil {
			q.client = client.GetClient()
		}
	}
	return q
}

func (s *MemoryMessageService) wakeMemoryTask(id string) error {
	return s.publisher.PublishTaskMessage(common.IngestionTaskSubject, common.TaskMessage{TaskType: common.TaskTypeMemory, TaskID: id})
}

func (s *MemoryMessageService) ReconcileMemoryTasks(ctx context.Context, limit int) error {
	if s.publisher == nil {
		return errors.New("memory publisher unavailable")
	}
	ids, err := s.tasks.ListDue(ctx, dao.DB, time.Now(), limit)
	if err != nil {
		return err
	}
	for _, id := range ids {
		if err := ctx.Err(); err != nil {
			return err
		}
		if err := s.wakeMemoryTask(id); err != nil {
			return err
		}
	}
	return nil
}

func generateRawMessageID(ctx context.Context, q memoryQueue) (int64, error) {
	if q.client == nil {
		return 0, errors.New("memory counter unavailable")
	}
	id, err := q.client.Incr(ctx, q.prefix+"id_generator:memory").Result()
	if err != nil || id <= 0 {
		return 0, errors.New("memory counter unavailable")
	}
	return id, nil
}

func buildRawMessage(rawMessageID int64, memoryID string, msg MemoryMessage) map[string]any {
	content := fmt.Sprintf("User Input: %s\nAgent Response: %s",
		msg.UserInput, msg.AgentResponse)
	return map[string]any{
		"message_id":   rawMessageID,
		"message_type": "raw",
		"source_id":    int64(0),
		"memory_id":    memoryID,
		"user_id":      msg.UserID,
		"agent_id":     msg.AgentID,
		"session_id":   msg.SessionID,
		"content":      content,
		"valid_at":     time.Now().Format("2006-01-02 15:04:05"),
		"invalid_at":   nil,
		"forget_at":    nil,
		"status":       true,
	}
}

func buildTaskRow(rawMessageID int64, memoryID string) map[string]any {
	return map[string]any{
		"id":           utility.GenerateUUID(),
		"doc_id":       memoryID,
		"task_type":    "memory",
		"progress":     0.0,
		"progress_msg": "",
		"begin_at":     time.Now(),
		"digest":       fmt.Sprintf("%d", rawMessageID),
	}
}

func taskFromRow(row map[string]any) *entity.Task {
	digest := fmt.Sprint(row["digest"])
	progressMsg, _ := row["progress_msg"].(string)
	beginAt, _ := row["begin_at"].(time.Time)
	if beginAt.IsZero() {
		now := time.Now()
		beginAt = now
	}
	return &entity.Task{
		ID:          fmt.Sprint(row["id"]),
		DocID:       fmt.Sprint(row["doc_id"]),
		TaskType:    fmt.Sprint(row["task_type"]),
		Progress:    0,
		ProgressMsg: &progressMsg,
		BeginAt:     &beginAt,
		Digest:      &digest,
	}
}

func (s *MemoryMessageService) embedAndSave(ctx context.Context, mem *CreateMemoryResponse, raw map[string]any, task map[string]any, durable *entity.MemoryTask) error {
	if s == nil || s.memories == nil || mem == nil {
		return types.ErrMemoryWriteUnavailable
	}
	store, ok := s.memories.docEngine.(memoryAppender)
	if !ok {
		return types.ErrMemoryWriteUnavailable
	}
	content, _ := raw["content"].(string)
	expr, err := s.memories.memoryMessageDenseExpr(ctx, content, &mem.Memory, 1, 0)
	if err != nil {
		return err
	}
	raw[expr.VectorColumnName] = expr.EmbeddingData
	rawID, _ := raw["message_id"].(int64)
	index, id, err := types.MemoryMessageAddress(mem.TenantID, mem.ID, rawID)
	if err != nil {
		return err
	}
	raw["id"] = id
	if err = s.memories.docEngine.CreateChunkStore(ctx, index, mem.ID, len(expr.EmbeddingData), ""); err != nil {
		return err
	}
	// Roll back the task if create-only insertion loses an ID race or fails.
	return dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		if err := s.insertTask(ctx, tx, task); err != nil {
			return err
		}
		if durable != nil {
			if err := tx.Create(durable).Error; err != nil {
				return err
			}
		}
		ids, err := store.InsertMemoryMessage(ctx, index, mem.ID, raw)
		if err != nil {
			return err
		}
		if len(ids) != 1 || ids[0] != id {
			return errors.New("memory insert not confirmed")
		}
		return nil
	})
}

func (s *MemoryMessageService) insertTask(ctx context.Context, tx *gorm.DB, row map[string]any) error {
	return s.taskDAO.CreateMany(ctx, tx, []*entity.Task{taskFromRow(row)})
}

func queueMemoryTask(ctx context.Context, queue memoryQueue, memoryID, tenantID string, rawMessageID int64, task map[string]any, msg MemoryMessage) error {
	taskID := fmt.Sprint(task["id"])
	message := map[string]any{
		"id":        taskID,
		"task_id":   taskID,
		"task_type": task["task_type"],
		"memory_id": memoryID,
		"tenant_id": tenantID,
		"source_id": rawMessageID,
		"message_dict": map[string]any{
			"user_id":        msg.UserID,
			"agent_id":       msg.AgentID,
			"session_id":     msg.SessionID,
			"user_input":     msg.UserInput,
			"agent_response": msg.AgentResponse,
		},
	}

	payload, err := json.Marshal(message)
	if err != nil {
		return err
	}
	// Retry a lost acknowledgement without duplicating the extraction task.
	script := `if redis.call("EXISTS",KEYS[1])==1 then return 1 end
        redis.call("XADD",KEYS[2],"*","message",ARGV[1])
        redis.call("SET",KEYS[1],"1","EX",86400)
        return 1`
	keys := []string{queue.prefix + "memory-published:" + taskID, queue.prefix + memoryTaskQueueName(0)}
	publishCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
	defer cancel()
	for range 2 {
		if queue.client.Eval(publishCtx, script, keys, string(payload)).Err() == nil {
			return nil
		}
	}
	return errors.New("memory task publication unconfirmed")
}

func memoryTaskQueueName(priority int) string {
	return fmt.Sprintf("te.%d.common", priority)
}
