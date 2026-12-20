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
	"context"
	"fmt"
	"strings"

	"multirag/internal/entity/models"
	"multirag/internal/service"
)

// TaskHandler dispatches document processing tasks by task_type.
// Mirrors Python task_handler.py:handle().
type TaskHandler struct {
	ctx                *TaskContext
	newDataflowService func(ctx *TaskContext, dataflowID string) (*PipelineExecutor, error)
}

// NewTaskHandler creates a TaskHandler for the given task context.
func NewTaskHandler(ctx *TaskContext) *TaskHandler {
	return &TaskHandler{
		ctx: ctx,
		newDataflowService: func(ctx *TaskContext, dataflowID string) (*PipelineExecutor, error) {
			return NewDataflowService(ctx, dataflowID, 0, 0)
		},
	}
}

func (h *TaskHandler) WithDataflowServiceFactory(factory func(ctx *TaskContext, dataflowID string) (*PipelineExecutor, error)) *TaskHandler {
	h.newDataflowService = factory
	return h
}

// Handle routes the task by type and executes the appropriate handler.
func (h *TaskHandler) Handle() error {
	if h.ctx == nil {
		return fmt.Errorf("task handler: nil context")
	}
	taskType := h.ctx.TaskType
	if taskType == "" {
		// Determine task type - use PipelineID presence as indicator for dataflow
		taskType = "dataflow" // Default to dataflow for now
		if h.ctx.PipelineID == "" {
			taskType = "standard"
		}
	}

	if taskType == "dataflow" || strings.HasPrefix(taskType, "dataflow_") {
		return h.handleDataflow()
	}
	return fmt.Errorf("unsupported ingestion task type %q", taskType)
}

func (h *TaskHandler) handleDataflow() error {
	svc, err := h.newDataflowService(h.ctx, strings.TrimSpace(h.ctx.PipelineID))
	if err != nil {
		return err
	}
	ctx := h.ctx.Ctx
	if ctx == nil {
		ctx = context.Background()
	}
	return svc.Run(ctx)
}

// BindEmbeddingModel creates an embedding model for the task's tenant.
// Returns the model and its vector dimension.
// Mirrors Python: _bind_embedding_model (task_handler.py:204)
func (h *TaskHandler) BindEmbeddingModel() (*models.EmbeddingModel, int, error) {
	if h.ctx == nil || h.ctx.KB.TenantID == "" || h.ctx.KB.TenantID != h.ctx.Tenant.ID {
		return nil, 0, fmt.Errorf("missing embedding scope")
	}
	ctx := h.ctx.Ctx
	if ctx == nil {
		ctx = context.Background()
	}
	model, err := service.IngestionEmbeddingModel(ctx, &h.ctx.KB)
	if err != nil {
		return nil, 0, fmt.Errorf("bind embedding model: %w", err)
	}

	dim, err := getEmbeddingDimension(model)
	if err != nil {
		return nil, 0, fmt.Errorf("bind embedding model: %w", err)
	}
	return model, dim, err
}

// getEmbeddingDimension encodes a test string to determine vector dimension.
func getEmbeddingDimension(model *models.EmbeddingModel) (int, error) {
	embeds, err := model.Embed([]string{"ok"})
	if err != nil {
		return 0, fmt.Errorf("test encode failed: %w", err)
	}
	if len(embeds) == 0 {
		return 0, fmt.Errorf("test encode returned no embeddings")
	}
	return len(embeds[0].Embedding), nil
}
