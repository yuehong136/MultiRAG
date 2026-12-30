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
	"errors"
	"fmt"
	"time"

	"multirag/internal/engine"
)

const (
	defaultChunkBulkSize = 32
	embeddingStart       = 0.82
	indexingStart        = 0.90
	indexingEnd          = 0.99 // Only a committed task can report completion.
)

// Both operations must use the same engine instance. Engines without explicit
// refresh support retain their normal per-request visibility guarantees.
type deferredChunkStore interface {
	InsertChunksNoRefresh(context.Context, []map[string]any, string, string) ([]string, error)
	RefreshChunks(context.Context, string) error
}

type chunkIndexWriter struct {
	insert  func(context.Context, []map[string]any, string, string) ([]string, error)
	refresh func(context.Context, string) error
}

func newChunkIndexWriter() (chunkIndexWriter, error) {
	store := engine.Get()
	if store == nil {
		return chunkIndexWriter{}, errors.New("document engine unavailable")
	}
	if bulk, ok := store.(deferredChunkStore); ok {
		return chunkIndexWriter{insert: bulk.InsertChunksNoRefresh, refresh: bulk.RefreshChunks}, nil
	}
	return chunkIndexWriter{insert: store.InsertChunks}, nil
}

func (s *PipelineExecutor) insertChunks(ctx context.Context, chunks []map[string]any) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	writer, err := s.indexWriter()
	if err != nil {
		return err
	}
	baseName := fmt.Sprintf("multirag_%s", s.taskCtx.Tenant.ID)
	if engine.GetEngineType() == engine.EngineInfinity {
		baseName += "_" + s.KB().Name
	}
	dataset := s.KB().ID
	if len(chunks) == 0 {
		_, err = writer.insert(ctx, chunks, baseName, dataset)
		return err
	}
	err = writer.writeBatches(ctx, chunks, baseName, dataset, s.docBulkSize, s.progress)
	if writer.refresh != nil {
		if err == nil {
			err = writer.refresh(ctx, baseName)
		}
		if err != nil {
			// PersistIngestion compensates with delete-by-query. Even a failed
			// bulk can have accepted items, so make them visible before cleanup.
			cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
			defer cancel()
			if refreshErr := writer.refresh(cleanup, baseName); refreshErr != nil {
				return errors.Join(err, fmt.Errorf("refresh before ingestion rollback: %w", refreshErr))
			}
		}
	}
	if err != nil {
		return err
	}
	return ctx.Err()
}

func (w chunkIndexWriter) writeBatches(ctx context.Context, chunks []map[string]any, base, dataset string, size int, progress ProgressFunc) error {
	for start := 0; start < len(chunks); {
		if err := ctx.Err(); err != nil {
			return err
		}
		end := start + min(size, len(chunks)-start)
		batch := chunks[start:end]
		for _, row := range batch {
			row["kb_id"] = dataset
			if _, ok := row["available_int"]; !ok {
				row["available_int"] = 1
			}
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		failures, err := w.insert(ctx, batch, base, dataset)
		if err != nil {
			return err
		}
		if len(failures) > 0 {
			return fmt.Errorf("failed to index %d chunks", len(failures))
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		progress(indexingStart+(indexingEnd-indexingStart)*float64(end)/float64(len(chunks)), "")
		start = end
	}
	return ctx.Err()
}
