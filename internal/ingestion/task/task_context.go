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

package task

import (
	docsvc "multirag/internal/service/document"

	"context"
	"fmt"
	"strings"
	"time"

	"golang.org/x/sync/semaphore"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
)

// TaskLog represents a task execution log entry.
type TaskLog struct {
	StartTime   time.Time              `json:"start_time"`
	EndTime     time.Time              `json:"end_time"`
	Description string                 `json:"description"`
	Details     map[string]interface{} `json:"details"`
}

// TaskContext holds the full task context loaded from DB, equivalent to Python TaskService.get_task().
// Entity types are embedded directly to avoid manual field mapping.
type TaskContext struct {
	// Context and execution control (from service package)
	Ctx        context.Context
	TaskHandle common.TaskHandle

	// IngestionTask is the ingestion task entity (from service package)
	IngestionTask *entity.IngestionTask

	// Progress and status tracking (from service package)
	Logs         []*TaskLog
	Progress     int32
	ErrorMessage string

	// Task type for handling dispatch
	TaskType string

	// Business data (original task package fields)
	Doc    entity.Document
	KB     entity.Knowledgebase
	Tenant entity.Tenant

	// pipeline used to parse the document
	PipelineID string

	// File is an optional file object for dataflow pipeline debugging.
	// Mirrors Python: task["file"] — passed through to Pipeline.run().
	File any

	// EmbedLimiter limits embedding API concurrency.
	// If nil, no concurrency limit is applied.
	// Mirrors Python: ctx.embed_limiter (asyncio.Semaphore)
	EmbedLimiter *semaphore.Weighted

	// ProgressFunc updates the task-level progress state.
	// If nil, a no-op callback is used.
	ProgressFunc ProgressFunc
}

// NewTaskContextForScheduling creates a lightweight TaskContext for queue scheduling.
// This only sets the scheduling-related fields, not the full business data.
func NewTaskContextForScheduling(ctx context.Context, task *entity.IngestionTask, handle common.TaskHandle) *TaskContext {
	return &TaskContext{
		Ctx:           ctx,
		IngestionTask: task,
		TaskHandle:    handle,
	}
}

// LoadFromIngestionTask loads the full task context from an IngestionTask.
// It follows the FK chain: ingestion task → document → knowledgebase → tenant.
func LoadFromIngestionTask(ctx context.Context, ingestionTask *entity.IngestionTask) (*TaskContext, error) {

	if ingestionTask == nil || ingestionTask.ID == "" || ingestionTask.DatasetID == "" || ingestionTask.UserID == "" || ingestionTask.DocumentID == "" || ingestionTask.DocumentID == CanvasDebugDocID {
		return nil, fmt.Errorf("missing task document scope")
	}
	doc, err := dao.NewDocumentDAO().GetByID(ctx, dao.DB, ingestionTask.DocumentID)
	if err != nil || doc == nil || doc.KbID != ingestionTask.DatasetID || doc.Status == nil || *doc.Status != "1" {
		return nil, fmt.Errorf("task document unavailable")
	}
	kb, err := docsvc.AuthorizeDocumentDelete(dao.DB.WithContext(ctx), doc.KbID, ingestionTask.UserID, false)
	if err != nil {
		return nil, err
	}
	tenant, err := dao.NewTenantDAO().GetByIDWithContext(ctx, kb.TenantID)
	if err != nil || tenant == nil || tenant.Status == nil || *tenant.Status != "1" {
		return nil, fmt.Errorf("task tenant unavailable")
	}
	pipelineID := docsvc.ResolveIngestionPipelineID(doc, kb)
	if expected, exists := ingestionTask.Schema["pipeline_id"]; exists {
		id, ok := expected.(string)
		if !ok || strings.TrimSpace(id) == "" || strings.TrimSpace(id) != pipelineID {
			return nil, fmt.Errorf("document pipeline changed")
		}
	}
	if expected, exists := ingestionTask.Schema["parser_id"]; exists {
		id, ok := expected.(string)
		if !ok || pipelineID != "" || common.CanonicalParserID(id) != common.CanonicalParserID(doc.ParserID) {
			return nil, fmt.Errorf("document parser changed")
		}
	}
	if pipelineID == "" && len(ingestionTask.Schema) == 0 {
		dsl, err := docsvc.BuiltinDocumentDSL(doc)
		if err != nil {
			return nil, err
		}
		ingestionTask.Schema = entity.JSONMap{"dsl": dsl, "parser_id": doc.ParserID}
	}
	if ingestionTask.Schema["dsl"] != nil || ingestionTask.Schema["pipeline"] != nil {
		pipelineID = ingestionTask.ID
	}
	if pipelineID == "" {
		return nil, fmt.Errorf("missing ingestion DSL or document pipeline")
	}
	return &TaskContext{
		IngestionTask: ingestionTask,
		TaskType:      "dataflow",
		PipelineID:    pipelineID,
		Doc:           *doc,
		KB:            *kb,
		Tenant:        *tenant,
	}, nil
}

// Load loads the full task context following the FK chain: document → knowledgebase → tenant.
// Kept for backward compatibility.
func Load(ctx context.Context, docID string) (*TaskContext, error) {
	doc, err := dao.NewDocumentDAO().GetByID(ctx, dao.DB, docID)
	if err != nil || doc == nil {
		return nil, fmt.Errorf("error when load document %s : %w", docID, err)
	}

	kb, err := dao.NewKnowledgebaseDAO().GetByID(ctx, dao.DB, doc.KbID)
	if err != nil || kb == nil {
		return nil, fmt.Errorf("error when load knowledgebase %s: %w", doc.KbID, err)
	}

	tenant, err := dao.NewTenantDAO().GetByIDWithContext(ctx, kb.TenantID)
	if err != nil || tenant == nil {
		return nil, fmt.Errorf("error when load tenant %s: %w", kb.TenantID, err)
	}

	pipelineID := docsvc.ResolveIngestionPipelineID(doc, kb)

	return &TaskContext{
		TaskType:   "dataflow",
		PipelineID: pipelineID,
		Doc:        *doc,
		KB:         *kb,
		Tenant:     *tenant,
	}, nil
}

// LoadTaskContext loads the full task context following the FK chain: task → document → knowledgebase → tenant.
// Kept for backward compatibility.
func LoadTaskContext(ctx context.Context, taskID string) (*TaskContext, error) {
	task, err := dao.NewTaskDAO().GetByID(ctx, dao.DB, taskID)
	if err != nil {
		return nil, fmt.Errorf("task %s: %w", taskID, err)
	}

	doc, err := dao.NewDocumentDAO().GetByID(ctx, dao.DB, task.DocID)
	if err != nil || doc == nil {
		return nil, fmt.Errorf("document %s for task %s: %w", task.DocID, taskID, err)
	}

	kb, err := dao.NewKnowledgebaseDAO().GetByID(ctx, dao.DB, doc.KbID)
	if err != nil || kb == nil {
		return nil, fmt.Errorf("knowledgebase %s for doc %s: %w", doc.KbID, doc.ID, err)
	}

	tenant, err := dao.NewTenantDAO().GetByIDWithContext(ctx, kb.TenantID)
	if err != nil || tenant == nil {
		return nil, fmt.Errorf("tenant %s for kb %s: %w", kb.TenantID, kb.ID, err)
	}

	pipelineID := docsvc.ResolveIngestionPipelineID(doc, kb)

	return &TaskContext{
		TaskType:     task.TaskType,
		PipelineID:   pipelineID,
		Doc:          *doc,
		KB:           *kb,
		Tenant:       *tenant,
		ProgressFunc: func(prog float64, msg string) {},
	}, nil
}
