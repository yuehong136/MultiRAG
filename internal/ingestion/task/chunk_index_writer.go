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

	"multirag/internal/engine"
)

func (s *PipelineExecutor) insertChunks(ctx context.Context, chunks []map[string]any) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	baseName := fmt.Sprintf("multirag_%s", s.taskCtx.Tenant.ID)
	if engine.GetEngineType() == engine.EngineInfinity {
		baseName += "_" + s.KB().Name
	}
	for _, ck := range chunks {
		ck["kb_id"] = s.KB().ID
		if _, ok := ck["available_int"]; !ok {
			ck["available_int"] = 1
		}
	}
	if len(chunks) == 0 {
		_, err := s.insertChunksFunc(ctx, chunks, baseName, s.taskCtx.Doc.KbID)
		return err
	}
	bulkSize := s.docBulkSize
	if bulkSize <= 0 {
		bulkSize = len(chunks)
	}
	for b := 0; b < len(chunks); b += bulkSize {
		end := b + bulkSize
		if end > len(chunks) {
			end = len(chunks)
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		failures, err := s.insertChunksFunc(ctx, chunks[b:end], baseName, s.taskCtx.Doc.KbID)
		if err != nil {
			return err
		}
		if len(failures) > 0 {
			return fmt.Errorf("failed to index %d chunks", len(failures))
		}
		if (b/bulkSize)%128 == 0 {
			s.progress(0.8+0.1*float64(b+1)/float64(len(chunks)), "")
		}
	}
	return nil
}
