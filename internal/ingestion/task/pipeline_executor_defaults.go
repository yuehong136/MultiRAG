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
	"encoding/json"
	"errors"
	"fmt"

	"multirag/internal/dao"
	"multirag/internal/entity"
	componentpkg "multirag/internal/ingestion/component"
	pipelinepkg "multirag/internal/ingestion/pipeline"
	"multirag/internal/service"
)

func (s *PipelineExecutor) defaultLoadDSL(ctx context.Context, dataflowID string) (string, string, error) {
	if s == nil || s.taskCtx == nil {
		return "", "", fmt.Errorf("pipeline executor: nil task context")
	}
	if dataflowID == "" {
		return "", "", fmt.Errorf("pipeline executor: empty dataflow id")
	}
	if t := s.taskCtx.IngestionTask; t != nil {
		for _, key := range []string{"pipeline", "dsl"} {
			value, ok := t.Schema[key]
			if !ok {
				continue
			}
			var raw []byte
			switch v := value.(type) {
			case []byte:
				raw = v
			case string:
				raw = []byte(v)
			default:
				var err error
				raw, err = json.Marshal(v)
				if err != nil {
					return "", "", err
				}
			}
			if !json.Valid(raw) {
				return "", "", errors.New("invalid ingestion DSL")
			}
			return string(raw), dataflowID, nil
		}
	}
	if s.taskCtx.TaskType != "replay" && s.taskCtx.TaskType != "dataflow_rerun" {
		var canvas entity.UserCanvas
		err := dao.DB.WithContext(ctx).Where("id=? AND user_id=?", dataflowID, s.Tenant().ID).Take(&canvas).Error
		if err != nil {
			return "", "", fmt.Errorf("load dataflow canvas %s: %w", dataflowID, err)
		}
		if canvas.Title != nil {
			title := []rune(*canvas.Title)
			value := string(title[:min(32, len(title))])
			s.pipelineTitle = &value
		}
		raw, err := json.Marshal(canvas.DSL)
		if err != nil {
			return "", "", fmt.Errorf("marshal canvas dsl %s: %w", dataflowID, err)
		}
		return string(raw), dataflowID, nil
	}
	var pipelineLog entity.PipelineOperationLog
	if err := dao.DB.WithContext(ctx).Where("id=? AND tenant_id=? AND kb_id=? AND document_id=?", dataflowID, s.Tenant().ID, s.KB().ID, s.Doc().ID).First(&pipelineLog).Error; err != nil {
		return "", "", fmt.Errorf("load pipeline log %s: %w", dataflowID, err)
	}
	raw, err := json.Marshal(pipelineLog.DSL)
	if err != nil {
		return "", "", fmt.Errorf("marshal pipeline log dsl %s: %w", dataflowID, err)
	}
	correctedID := dataflowID
	if pipelineLog.PipelineID != nil && *pipelineLog.PipelineID != "" {
		correctedID = *pipelineLog.PipelineID
	}
	return string(raw), correctedID, nil
}

func (s *PipelineExecutor) defaultRunPipeline(ctx context.Context, dsl string) (map[string]any, string, error) {
	if s == nil || s.taskCtx == nil {
		return nil, dsl, fmt.Errorf("pipeline executor: nil task context")
	}

	if t := s.taskCtx.IngestionTask; t != nil {
		ctx = componentpkg.WithTaskDocument(ctx, t.UserID, t.DatasetID, t.DocumentID, service.ResolveIngestionModel)
		ctx = componentpkg.WithMediaModelResolver(ctx, s.taskCtx.Tenant.ID, service.ResolveIngestionMediaModel)
		ctx = componentpkg.WithPDFVisionModelResolver(ctx, service.ResolveIngestionPDFModel)
	}
	// Use doc ID as pipeline ID if available, otherwise a placeholder
	options := []pipelinepkg.PipelineOption{pipelinepkg.WithProgressSink(s.sink)}
	pipelineID := "pipeline_" + s.taskCtx.Doc.ID
	if s.taskCtx.IngestionTask != nil && s.taskCtx.IngestionTask.ID != "" {
		pipelineID = s.taskCtx.IngestionTask.ID
		options = append(options, pipelinepkg.WithDocumentAttempt(s.taskCtx.Doc.ID, s.taskCtx.IngestionTask.AttemptID))
	}
	pipe, err := pipelinepkg.NewPipelineFromDSL([]byte(dsl), pipelineID, options...)
	if err != nil {
		return nil, dsl, fmt.Errorf("compile pipeline dsl: %w", err)
	}
	inputs := map[string]any{}
	if s.taskCtx.Doc.ID != "" {
		inputs["doc_id"] = s.taskCtx.Doc.ID
	}
	if s.taskCtx.File != nil {
		inputs["file"] = s.taskCtx.File
	}
	inputs["tenant_id"] = s.taskCtx.Tenant.ID
	inputs["kb_id"] = s.taskCtx.KB.ID
	ctx = componentpkg.WithEmbeddingBatchSize(ctx, s.embeddingBatchSize)

	output, err := pipe.Run(ctx, inputs, nil)
	if err != nil {
		return nil, dsl, err
	}
	payload, err := pipelinepkg.ExtractPayload(dsl, output)
	if err != nil {
		return nil, dsl, err
	}
	return payload, dsl, nil
}
